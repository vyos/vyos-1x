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

import os

from sys import exit

from vyos.base import Warning
from vyos.config import Config
from vyos.configdep import set_dependents
from vyos.configdep import call_dependents
from vyos.configdep import set_dependents_initial
from vyos.configdep import call_dependents_initial
from vyos.configdict import get_interface_dict
from vyos.configdict import is_node_changed
from vyos.configdict import is_vrf_changed
from vyos.configdict import node_changed
from vyos.configdict import get_flowtable_interfaces
from vyos.configdiff import Diff
from vyos.configverify import verify_address
from vyos.configverify import verify_dhcpv6
from vyos.configverify import verify_interface_exists
from vyos.configverify import verify_mirror_redirect
from vyos.configverify import verify_mtu
from vyos.configverify import verify_mtu_ipv6
from vyos.configverify import verify_vlan_config
from vyos.configverify import verify_vrf
from vyos.configverify import verify_bond_bridge_member
from vyos.configverify import verify_eapol
from vyos.ethtool import Ethtool
from vyos.netlink import coalesce
from vyos.ifconfig import EthernetIf
from vyos.ifconfig import BondIf
from vyos.ifconfig import Interface
from vyos.ifconfig.interface import vlan_qos_changed
from vyos.utils.dict import dict_search
from vyos.utils.dict import dict_to_paths_values
from vyos.utils.dict import dict_set
from vyos.utils.dict import dict_delete
from vyos.utils.network import get_vrf_tableid
from vyos.utils.process import is_systemd_service_running
from vyos.utils.file import read_file
from vyos.vpp.config_deps import deps_bond_dict
from vyos.vpp.config_deps import deps_bridge_dict
from vyos.vpp.config_deps import deps_xconnect_dict
from vyos.vpp.config_resource_checks.memory import no_multi_seg_fits
from vyos.vpp.config_verify import verify_vpp_remove_interface
from vyos.vpp.config_verify import verify_vpp_mac_change_supported
from vyos.vpp.control_vpp import VPPControl
from vyos.vpp import status as vpp_status
from vyos.vpp.state_check.interfaces import check_interfaces
from vyos import ConfigError
from vyos.vpp.config_resource_checks.capacity import ResourceCheck
from vyos.vpp.config_resource_checks.capacity import is_vpp_interface
from vyos import airbag
airbag.enable()

def cli_path(option_path: str) -> str:
    """ Undo key mangling of a dotted option path for user-facing messages """
    return option_path.replace('.', ' ').replace('_', '-')

def update_bond_options(conf: Config, eth_conf: dict) -> list:
    """
    Return list of blocked options if interface is a bond member
    :param conf: Config object
    :type conf: Config
    :param eth_conf: Ethernet config dictionary
    :type eth_conf: dict
    :return: List of blocked options
    :rtype: list
    """
    blocked_list = []
    bond_name = list(eth_conf['is_bond_member'].keys())[0]
    config_without_defaults = conf.get_config_dict(
        ['interfaces', 'ethernet', eth_conf['ifname']],
        key_mangling=('-', '_'),
        get_first_key=True,
        no_tag_node_value_mangle=True,
        with_defaults=False,
        with_recursive_defaults=False)
    config_with_defaults = conf.get_config_dict(
        ['interfaces', 'ethernet', eth_conf['ifname']],
        key_mangling=('-', '_'),
        get_first_key=True,
        no_tag_node_value_mangle=True,
        with_defaults=True,
        with_recursive_defaults=True)
    bond_config_with_defaults = conf.get_config_dict(
        ['interfaces', 'bonding', bond_name],
        key_mangling=('-', '_'),
        get_first_key=True,
        no_tag_node_value_mangle=True,
        with_defaults=True,
        with_recursive_defaults=True)
    eth_dict_paths = dict_to_paths_values(config_without_defaults)
    eth_path_base = ['interfaces', 'ethernet', eth_conf['ifname']]

    #if option is configured under ethernet section
    for option_path, option_value in eth_dict_paths.items():
        bond_option_value = dict_search(option_path, bond_config_with_defaults)

        #If option is allowed for changing then continue
        if option_path in EthernetIf.get_bond_member_allowed_options():
            continue
        # if option is inherited from bond then set valued from bond interface
        if option_path in BondIf.get_inherit_bond_options():
            # If option equals to bond option then do nothing
            if option_value == bond_option_value:
                continue
            else:
                # if ethernet has option and bond interface has
                # then copy it from bond
                if bond_option_value is not None:
                    if is_node_changed(conf, eth_path_base + option_path.split('.')):
                        Warning(
                            f'Cannot apply "{cli_path(option_path)}" to "{option_value}".' \
                            f' Interface "{eth_conf["ifname"]}" is a bond member.' \
                            f' Option is inherited from bond "{bond_name}"')
                    dict_set(option_path, bond_option_value, eth_conf)
                    continue
                # if ethernet has option and bond interface does not have
                # then delete it form dict and do not apply it
                else:
                    if is_node_changed(conf, eth_path_base + option_path.split('.')):
                        Warning(
                            f'Cannot apply "{cli_path(option_path)}".' \
                            f' Interface "{eth_conf["ifname"]}" is a bond member.' \
                            f' Option is inherited from bond "{bond_name}"')
                    dict_delete(option_path, eth_conf)
        blocked_list.append(option_path)

    # if inherited option is not configured under ethernet section but configured under bond section
    for option_path in BondIf.get_inherit_bond_options():
        bond_option_value = dict_search(option_path, bond_config_with_defaults)
        if bond_option_value is not None:
            if option_path not in eth_dict_paths:
                if is_node_changed(conf, eth_path_base + option_path.split('.')):
                    Warning(
                        f'Cannot apply "{cli_path(option_path)}" to "{dict_search(option_path, config_with_defaults)}".' \
                        f' Interface "{eth_conf["ifname"]}" is a bond member. ' \
                        f'Option is inherited from bond "{bond_name}"')
                dict_set(option_path, bond_option_value, eth_conf)
    eth_conf['bond_blocked_changes'] = blocked_list
    return None

def _vpp_no_multi_seg_change(conf: Config) -> bool:
    """Whether VPP must be reconfigured to flip 'no-multi-seg' (T9146)

    True only when the flag the current config requires differs from the one VPP
    is running with
    """
    # VPP is down: nothing to reconfigure now; the flag is recomputed the next
    # time vpp.py runs (a 'vpp' commit or boot).
    if not is_systemd_service_running('vpp.service'):
        return False

    # Largest MTU across all VPP-bound interfaces - the flag depends on the max,
    # not just the interface being changed, so a change that leaves a bigger
    # interface in place does not needlessly flip it.
    vpp_ifaces = conf.list_nodes(['vpp', 'settings', 'interface'], default=[])
    max_mtu = max(
        (
            int(conf.return_value(['interfaces', 'ethernet', iface, 'mtu']) or 1500)
            for iface in vpp_ifaces
        ),
        default=1500,
    )
    # buffer data-size (default 2048) that the frame must fit under 'no-multi-seg'
    data_size = int(
        conf.return_value(
            ['vpp', 'settings', 'resource-allocation', 'buffers', 'data-size']
        )
        or 2048
    )
    # what the new config requires after MTU change
    desired = no_multi_seg_fits(max_mtu, data_size)

    # read the flag VPP is actually running with from its generated startup.conf
    try:
        current = 'no-multi-seg' in read_file('/run/vpp/vpp.conf')
    except OSError:
        # Running state unknown: reconfigure only when 'no-multi-seg' must be
        # off (an oversized frame would drop otherwise). When it should be on,
        # multi-seg is a safe fallback, so skip the restart.
        return not desired

    # reconfigure VPP only when the flag actually flips
    return current != desired


def get_config(config=None):
    """
    Retrieve CLI config as dictionary. Dictionary can never be empty, as at least the
    interface name will be added or a deleted flag
    """
    if config:
        conf = config
    else:
        conf = Config()

    base = ['interfaces', 'ethernet']
    ifname, ethernet = get_interface_dict(conf, base, with_pki=True)

    # T5862 - default MTU is not acceptable in some environments
    # There are cloud environments available where the maximum supported
    # ethernet MTU is e.g. 1450 bytes, thus we clamp this to the adapters
    # maximum MTU value or 1500 bytes - whatever is lower
    if 'mtu' not in ethernet:
        try:
            ethernet['mtu'] = '1500'
            max_mtu = EthernetIf(ifname).get_max_mtu()
            if max_mtu < int(ethernet['mtu']):
                ethernet['mtu'] = str(max_mtu)
        except Exception:
            pass
        # For a VPP-bound interface the max MTU read above is the LCP tap's, not
        # the dataplane NIC's, so clamp the default to the real NIC limit instead
        # - otherwise the default would be rejected at commit.
        if conf.exists(['vpp', 'settings', 'interface', ifname]) and (
            is_systemd_service_running('vpp.service')
        ):
            vpp_max_mtu = VPPControl().get_iface_max_mtu(ifname)
            if vpp_max_mtu is not None and vpp_max_mtu < int(ethernet['mtu']):
                ethernet['mtu'] = str(vpp_max_mtu)

    if 'is_bond_member' in ethernet:
        update_bond_options(conf, ethernet)

    tmp = is_node_changed(conf, base + [ifname, 'speed'])
    if tmp: ethernet.update({'speed_duplex_changed': {}})

    tmp = is_node_changed(conf, base + [ifname, 'duplex'])
    if tmp: ethernet.update({'speed_duplex_changed': {}})

    # T9228: Some NIC drivers do not support changing all settings we offer on
    # the CLI. The warning telling the user about the missing driver support is
    # emitted while applying the configuration - which happens on every commit
    # touching this interface. Record which nodes have been changed so the
    # warning is only displayed if the node in question was altered, and not on
    # any unrelated change like an interface description or IP address.
    tmp = node_changed(
        conf,
        base + [ifname, 'offload'],
        key_mangling=('-', '_'),
        expand_nodes=Diff.ADD | Diff.DELETE,
    )
    if tmp:
        ethernet.update({'offload_changed': tmp})

    for node, key in {
        'disable-flow-control': 'flow_control_changed',
        'ring-buffer': 'ring_buffer_changed',
        'interrupt-coalescing': 'coalesce_changed',
        'switchdev': 'switchdev_changed',
    }.items():
        tmp = is_node_changed(conf, base + [ifname, node])
        if tmp:
            ethernet.update({key: {}})

    ethernet['flowtable_interfaces'] = get_flowtable_interfaces(conf)

    vpp_config = conf.get_config_dict(
        ['vpp'],
        key_mangling=('-', '_'),
        get_first_key=True,
        no_tag_node_value_mangle=True,
    )
    if vpp_config:
        ethernet['vpp'] = vpp_config
        ethernet['vpp']['interfaces_vpp'] = conf.get_config_dict(
            ['interfaces', 'vpp'],
            key_mangling=('-', '_'),
            get_first_key=True,
            no_tag_node_value_mangle=True,
        )
        ethernet['vpp_bond_members'] = deps_bond_dict(conf)
        ethernet['vpp_bridge_members'] = deps_bridge_dict(conf)
        ethernet['vpp_xconnect_members'] = deps_xconnect_dict(conf)

    # PPPoE uses a VLAN range on this VPP ethernet: when a VLAN is added,
    # deleted or changed, run the PPPoE script. It maps the VLANs of the range
    # in VPP and restarts the server if needed
    has_vpp_interface = conf.exists(['vpp', 'settings', 'interface', ifname])
    has_pppoe_vlan = conf.exists(
        ['service', 'pppoe-server', 'interface', ifname, 'vlan']
    )

    def _vlan_changed(vlan):
        return node_changed(
            conf,
            base + [ifname, vlan],
            recursive=True,
            expand_nodes=Diff.ADD | Diff.DELETE,
        )

    has_vlan_changes = any(_vlan_changed(vlan) for vlan in ('vif', 'vif-s'))

    if has_vpp_interface and has_pppoe_vlan and has_vlan_changes:
        set_dependents('pppoe_server', conf)

    # Protocols static arp dependency
    if 'static_arp' in ethernet:
        set_dependents('static_arp', conf)

    # this script rebuilds the NIC's VLANs after a VPP restart, and a NIC that
    # leaves VPP comes back with MPLS input off - protocols_mpls fixes both
    if (
        dict_search(f'settings.interface.{ifname}', vpp_config) is not None
        or is_node_changed(conf, ['vpp', 'settings', 'interface', ifname])
    ) and (
        # MPLS may be removed in this commit, its count in VPP has to go too
        conf.exists(['protocols', 'mpls', 'interface'])
        or conf.exists_effective(['protocols', 'mpls', 'interface'])
    ):
        set_dependents('mpls', conf)

        # VPP keeps the MPLS count of a deleted VLAN, so MPLS goes off on a VLAN
        # before it is deleted or recreated, protocols_mpls enables it again
        vlans = [
            *ethernet.get('vif_remove', {}),
            *ethernet.get('vif_s_remove', {}),
        ]
        for vif_id in ethernet.get('vif_s', {}):
            vif_s_path = base + [ifname, 'vif-s', vif_id]
            if is_node_changed(conf, vif_s_path + ['protocol']):
                vlans.append(vif_id)
        ethernet['mpls_off_vlans'] = [f'{ifname}.{vlan}' for vlan in vlans]

    # Check vrf membership, to ensure firewall is updated
    if is_vrf_changed(conf, ifname):
        set_dependents('firewall', conf)

    # T9146: An MTU change on a VPP-bound interface can flip 'no-multi-seg';
    # reconfigure VPP only when it actually flips. An initial dependency is
    # used because a normal ethernet -> vpp one would cycle with the existing
    # vpp -> ethernet dependency.
    mtu_changed = is_node_changed(conf, base + [ifname, 'mtu'])
    if vpp_config and mtu_changed and _vpp_no_multi_seg_change(conf):
        set_dependents_initial('vpp', conf)
        # VPP restarts while this script applies its change: check the whole
        # candidate against the startup limits before that
        ethernet['vpp_resource_check'] = ResourceCheck.for_restart(conf)
    elif is_vpp_interface(conf, ifname):
        # VPP resources this change takes. A port that VPP does not use takes
        # none: other parts of the commit must not refuse it
        ethernet['vpp_resource_check'] = ResourceCheck.for_runtime(conf)

    return ethernet

def verify_speed_duplex(ethernet: dict, ethtool: Ethtool):
    """
     Verify speed and duplex
    :param ethernet: dictionary which is received from get_interface_dict
    :type ethernet: dict
    :param ethtool: Ethernet object
    :type ethtool: Ethtool
    """
    if ((ethernet['speed'] == 'auto' and ethernet['duplex'] != 'auto') or
            (ethernet['speed'] != 'auto' and ethernet['duplex'] == 'auto')):
        raise ConfigError(
            'Speed/Duplex mismatch. Must be both auto or manually configured')

    if ethernet['speed'] != 'auto' and ethernet['duplex'] != 'auto':
        # We need to verify if the requested speed and duplex setting is
        # supported by the underlying NIC.
        speed = ethernet['speed']
        duplex = ethernet['duplex']
        if not ethtool.check_speed_duplex(speed, duplex):
            raise ConfigError(
                f'Adapter does not support changing speed ' \
                f'and duplex settings to: {speed}/{duplex}!')


def verify_flow_control(ethernet: dict, ethtool: Ethtool):
    """
     Verify flow control
    :param ethernet: dictionary which is received from get_interface_dict
    :type ethernet: dict
    :param ethtool: Ethernet object
    :type ethtool: Ethtool
    """
    if 'disable_flow_control' in ethernet and 'flow_control_changed' in ethernet:
        if not ethtool.check_flow_control():
            Warning('Adapter does not support changing flow-control settings!')


def verify_ring_buffer(ethernet: dict, ethtool: Ethtool):
    """
     Verify ring buffer
    :param ethernet: dictionary which is received from get_interface_dict
    :type ethernet: dict
    :param ethtool: Ethernet object
    :type ethtool: Ethtool
    """
    if 'ring_buffer' in ethernet:
        max_rx = ethtool.get_ring_buffer_max('rx')
        if not max_rx:
            raise ConfigError(
                'Driver does not support RX ring-buffer configuration!')

        max_tx = ethtool.get_ring_buffer_max('tx')
        if not max_tx:
            raise ConfigError(
                'Driver does not support TX ring-buffer configuration!')

        rx = dict_search('ring_buffer.rx', ethernet)
        if rx and int(rx) > int(max_rx):
            raise ConfigError(f'Driver only supports a maximum RX ring-buffer ' \
                              f'size of "{max_rx}" bytes!')

        tx = dict_search('ring_buffer.tx', ethernet)
        if tx and int(tx) > int(max_tx):
            raise ConfigError(f'Driver only supports a maximum TX ring-buffer ' \
                              f'size of "{max_tx}" bytes!')


def verify_coalesce(ethernet: dict, ethtool: Ethtool):
    """
    Verify coalesce settings
    :param ethernet: dictionary which is received from get_interface_dict
    :type ethernet: dict
    :param ethtool: Ethernet object
    :type ethtool: Ethtool
    """
    if 'interrupt_coalescing' in ethernet:
        if not ethtool.check_coalesce():
            raise ConfigError('Driver does not fully support coalesce configuration!')

        for param in coalesce.get_all_params():
            if param in ethernet['interrupt_coalescing']:
                if not ethtool.check_coalesce(param):
                    param_name = param.replace('_', '-')
                    msg = f'Driver does not support "{param_name}" coalesce setting!'
                    raise ConfigError(msg)


def verify_offload(ethernet: dict, ethtool: Ethtool):
    """
     Verify offloading capabilities
    :param ethernet: dictionary which is received from get_interface_dict
    :type ethernet: dict
    :param ethtool: Ethernet object
    :type ethtool: Ethtool
    """
    if dict_search('offload.rps', ethernet) != None:
        if not os.path.exists(f'/sys/class/net/{ethernet["ifname"]}/queues/rx-0/rps_cpus'):
            raise ConfigError('Interface does not support RPS!')
    driver = ethtool.get_driver_name()
    # T3342 - Xen driver requires special treatment
    if driver == 'vif':
        if int(ethernet['mtu']) > 1500 and dict_search('offload.sg', ethernet) == None:
            raise ConfigError('Xen netback drivers requires scatter-gatter offloading '\
                              'for MTU size larger then 1500 bytes')

def verify_mac_change(ethernet: dict, ethtool: Ethtool):
    """
     Verify if ethernet card driver supports changing the interface MAC address.
     AWS ENA driver has no support for MAC address changes.

    :param ethernet: dictionary which is received from get_interface_dict
    :type ethernet: dict
    :param ethtool: Ethernet object
    :type ethtool: Ethtool
    """
    if 'mac' not in ethernet:
        return None
    if not ethtool.check_mac_change():
        raise ConfigError(f'Driver does not support changing MAC address!')

def verify_allowedbond_changes(ethernet: dict):
    """
     Verify changed options if interface is in bonding
    :param ethernet: dictionary which is received from get_interface_dict
    :type ethernet: dict
    """
    if 'bond_blocked_changes' in ethernet:
        for option in ethernet['bond_blocked_changes']:
            raise ConfigError(f'Cannot configure "{cli_path(option)}"' \
                              f' on interface "{ethernet["ifname"]}".' \
                              f' Interface is a bond member')

def verify_flowtable(ethernet: dict):
    ifname = ethernet['ifname']

    if 'deleted' in ethernet and ifname in ethernet['flowtable_interfaces']:
        raise ConfigError(f'Cannot delete interface "{ifname}", still referenced on a flowtable')

    if 'vif_remove' in ethernet:
        for vif in ethernet['vif_remove']:
            vifname = f'{ifname}.{vif}'

            if vifname in ethernet['flowtable_interfaces']:
                raise ConfigError(f'Cannot delete interface "{vifname}", still referenced on a flowtable')

    if 'vif_s_remove' in ethernet:
        for vifs in ethernet['vif_s_remove']:
            vifsname = f'{ifname}.{vifs}'

            if vifsname in ethernet['flowtable_interfaces']:
                raise ConfigError(f'Cannot delete interface "{vifsname}", still referenced on a flowtable')

    if 'vif_s' in ethernet:
        for vifs, vifs_conf in ethernet['vif_s'].items():
            if 'vif_c_delete' in vifs_conf:
                for vifc in vifs_conf['vif_c_delete']:
                    vifcname = f'{ifname}.{vifs}.{vifc}'

                    if vifcname in ethernet['flowtable_interfaces']:
                        raise ConfigError(f'Cannot delete interface "{vifcname}", still referenced on a flowtable')

def verify_vpp_remove_vif(ethernet: dict):
    """Ensure that VIF interfaces being removed are not used by VPP features"""
    ifname = ethernet['ifname']
    vpp_config = ethernet.get('vpp')

    if not vpp_config:
        return

    vlan_names = [
        f'{ifname}.{vif_id}'
        for vif_group in ['vif_remove', 'vif_s_remove']
        for vif_id in ethernet.get(vif_group, [])
    ]

    for vlan in vlan_names:
        verify_vpp_remove_interface(vlan, vpp_config)

def verify_vpp_mtu(ethernet: dict):
    """Reject an MTU larger than the NIC can handle on a VPP-bound interface.

    Otherwise, the kernel accepts the MTU while the VPP dataplane caps it at the
    NIC limit, leaving the two out of sync (T9161).
    """
    ifname = ethernet['ifname']
    if 'mtu' not in ethernet:
        return
    if dict_search(f'vpp.settings.interface.{ifname}', ethernet) is None:
        return
    if not is_systemd_service_running('vpp.service'):
        return

    max_mtu = VPPControl().get_iface_max_mtu(ifname)
    if max_mtu is None:
        return

    mtu = int(ethernet['mtu'])
    if mtu > max_mtu:
        raise ConfigError(
            f'Interface MTU {mtu} exceeds the maximum {max_mtu} '
            'supported by the VPP dataplane'
        )

def verify(ethernet):
    verify_flowtable(ethernet)
    verify_vpp_remove_vif(ethernet)

    if 'deleted' in ethernet:
        return None

    ifname = ethernet['ifname']
    verify_interface_exists(ethernet, ifname, state_required=True)
    verify_eapol(ethernet)
    verify_mirror_redirect(ethernet)
    # No need to check speed and duplex keys as both have default values
    ethtool = Ethtool(ifname)
    verify_speed_duplex(ethernet, ethtool)
    verify_flow_control(ethernet, ethtool)
    verify_ring_buffer(ethernet, ethtool)
    verify_offload(ethernet, ethtool)
    verify_mac_change(ethernet, ethtool)
    if (
        'mac' in ethernet
        and dict_search(f'vpp.settings.interface.{ifname}', ethernet) is not None
    ):
        verify_vpp_mac_change_supported(ifname)
    verify_vpp_mtu(ethernet)
    verify_coalesce(ethernet, ethtool)

    if 'is_bond_member' in ethernet:
        verify_bond_member(ethernet, ethtool)
    else:
        verify_ethernet(ethernet, ethtool)

    # VPP resources this change takes (runtime headroom check)
    if ethernet.get('vpp_resource_check'):
        ethernet['vpp_resource_check'].verify()


def verify_bond_member(ethernet: dict, ethtool: Ethtool) -> None:
    """
     Verification function for ethernet interface which is in bonding
    :param ethernet: dictionary which is received from get_interface_dict
    :type ethernet: dict
    """
    verify_allowedbond_changes(ethernet)
    return None

def verify_ethernet(ethernet: dict, ethtool: Ethtool) -> None:
    """
     Verification function for simple ethernet interface
    :param ethernet: dictionary which is received from get_interface_dict
    :type ethernet: dict
    """
    verify_mtu(ethernet)
    verify_mtu_ipv6(ethernet)
    verify_dhcpv6(ethernet)
    verify_address(ethernet)
    verify_vrf(ethernet)
    verify_bond_bridge_member(ethernet)
    # use common function to verify VLAN configuration
    verify_vlan_config(ethernet)
    return None

def generate(ethernet):
    return None

def apply(ethernet):
    ifname = ethernet['ifname']

    if 'mpls_off_vlans' in ethernet and is_systemd_service_running('vpp.service'):
        # the update also creates a VLAN again when its QoS differs from the
        # kernel, only the kernel state tells, the update uses the same check
        vlans = [
            *ethernet['mpls_off_vlans'],
            *[
                f'{ifname}.{vif_id}'
                for vif_id, vif in ethernet.get('vif', {}).items()
                if vlan_qos_changed(f'{ifname}.{vif_id}', vif)
            ],
        ]
        vpp_api = VPPControl()
        for vlan in vlans:
            vpp_api.disable_mpls(vlan)

    e = EthernetIf(ifname)
    if 'deleted' in ethernet:
        e.remove()
    else:
        e.update(ethernet)

    # run the dependents
    call_dependents()
    call_dependents_initial()

    vpp_iface_config = dict_search(f'vpp.settings.interface.{ifname}', ethernet)
    if vpp_iface_config is not None and is_systemd_service_running('vpp.service'):
        try:
            vpp_api = VPPControl()

            # Enable ip4-dhcp-client-detect/ip6-icmp-ra-punt features for
            # DHCP/DHCPv6/autoconf-configured interfaces. These features are
            # required for VPP to process DHCP(v6) packets and assign addresses.
            # Applies to the interface itself and its VLAN sub-interfaces
            # (vif, vif_s).vif-c (Q-in-Q) is intentionally excluded, as it is
            # not currently functional under VPP.
            dhcp_targets = [(ifname, ethernet)]
            dhcp_targets += [
                (vif['ifname'], vif) for vif in ethernet.get('vif', {}).values()
            ]
            dhcp_targets += [
                (vif_s['ifname'], vif_s) for vif_s in ethernet.get('vif_s', {}).values()
            ]

            for dhcp_ifname, dhcp_config in dhcp_targets:
                if 'dhcp' in dhcp_config.get('address', []):
                    vpp_api.enable_dhcp_client(dhcp_ifname)
                else:
                    vpp_api.disable_dhcp_client(dhcp_ifname)

                if 'dhcpv6' in dhcp_config.get('address', []) or (
                    'autoconf' in dhcp_config.get('ipv6', {}).get('address', {})
                ):
                    vpp_api.enable_icmpv6_ra_punt(dhcp_ifname)
                else:
                    vpp_api.disable_icmpv6_ra_punt(dhcp_ifname)

            # If the interface is managed by the VPP DPDK driver, synchronize runtime
            # parameters between Linux and the corresponding VPP LCP interfaces.
            # Sync MTU to the VPP LCP taps for the parent and its VLAN
            # sub-interfaces (linux-cp creates sub-interface taps with MTU 0).
            sync_vpp_lcp_mtu(ethernet, vpp_api)

            sync_vpp_lcp_vrf_tables(ethernet, vpp_api)

            # VPP requires promiscuous mode to pass VLAN-tagged traffic;
            # also keep it enabled for VPP bond, bridge and xconnect members
            needs_promisc = (
                'vif' in ethernet
                or 'vif_s' in ethernet
                or ifname in ethernet.get('vpp_bond_members', {})
                or ifname in ethernet.get('vpp_bridge_members', {})
                or ifname in ethernet.get('vpp_xconnect_members', {})
            )
            vpp_api.set_promisc(ifname, enable=needs_promisc)

            # The interface and its VLANs must be in VPP with the configured
            # admin state; a difference fails the commit
            if 'deleted' not in ethernet:
                check_interfaces(vpp_api, ethernet)
        except Exception as e:
            # 'vpp settings interface' owns it in VPP: nothing to remove here
            vpp_status.record_boot_failure(ifname, e)
            raise
        # A NIC that failed at boot is not in the running configuration. A
        # later 'vpp' commit runs this script for it as deleted, but its
        # configuration is still not applied: keep the record
        if 'deleted' not in ethernet:
            vpp_status.clear_failure(ifname)

    return None


def sync_vpp_lcp_mtu(ethernet: dict, vpp_api: VPPControl) -> None:
    """Sync each VPP interface's MTU to its dataplane sub-interface and LCP tap.

    A VPP VLAN sub-interface keeps the parent MTU on the dataplane, and its
    LCP tap is created with MTU 0. Neither matches the real kernel MTU (the
    sub-interface's own if set, else the parent's). Read the kernel MTU and
    set it on both, so the kernel, dataplane and tap agree. Q-in-Q (vif-c)
    is skipped, because VPP does not support it (T9161).
    """
    ifnames = [ethernet['ifname']]
    ifnames += [vlan_conf['ifname'] for vlan_conf in ethernet.get('vif', {}).values()]
    ifnames += [vlan_conf['ifname'] for vlan_conf in ethernet.get('vif_s', {}).values()]

    # Fetch all LCP pairs once and index by VPP (hardware) name; lcp_pair_find()
    # dumps every pair on each call, so avoid calling it per interface.
    lcp_tap_map = {
        pair.get('vpp_name_hw'): pair.get('vpp_name_kernel')
        for pair in vpp_api.lcp_pairs_list()
    }
    for iface in ifnames:
        lcp_name = lcp_tap_map.get(iface)
        if not lcp_name:
            continue
        mtu = Interface(iface).get_mtu()
        # The dataplane sub-interface and the tap both need setting: the former
        # otherwise keeps the parent-inherited MTU, the latter stays at 0.
        vpp_api.set_iface_mtu(iface, mtu)
        vpp_api.set_iface_mtu(lcp_name, mtu)


def sync_vpp_lcp_vrf_tables(ethernet: dict, vpp_api: VPPControl) -> None:
    """Synchronize VyOS VRF assignment to VPP IP FIB table binding."""

    def iter_vpp_lcp_vrf_targets() -> list[tuple[str, int]]:
        interfaces = [ethernet['ifname']]
        for vif in ethernet.get('vif', {}).values():
            interfaces.append(vif['ifname'])
        for vif_s in ethernet.get('vif_s', {}).values():
            interfaces.append(vif_s['ifname'])
            for vif_c in vif_s.get('vif_c', {}).values():
                interfaces.append(vif_c['ifname'])
        return [(iface, get_vrf_tableid(iface) or 0) for iface in interfaces]

    lcp_vpp_ifaces = {
        pair.get('vpp_name_hw')
        for pair in vpp_api.lcp_pairs_list()
        if pair.get('vpp_name_hw')
    }

    for ifname, table_id in iter_vpp_lcp_vrf_targets():
        if ifname not in lcp_vpp_ifaces:
            continue

        vpp_api.move_interface_to_ip_table_preserve_addresses(ifname, table_id)

if __name__ == '__main__':
    try:
        c = get_config()
        verify(c)
        generate(c)
        apply(c)
    except ConfigError as e:
        print(e)
        exit(1)
