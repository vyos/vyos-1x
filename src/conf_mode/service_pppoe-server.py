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
from vyos.configdict import get_accel_dict
from vyos.configdict import is_node_changed, node_changed
from vyos.configdiff import Diff
from vyos.configverify import verify_interface_exists
from vyos.configverify import verify_virtual_interface_exists
from vyos.template import render
from vyos.utils.process import call
from vyos.utils.process import is_systemd_service_active
from vyos.utils.dict import dict_search
from vyos.utils.misc import wait_for
from vyos.accel_ppp_util import verify_accel_ppp_name_servers
from vyos.accel_ppp_util import verify_accel_ppp_wins_servers
from vyos.accel_ppp_util import verify_accel_ppp_authentication
from vyos.accel_ppp_util import verify_accel_ppp_ip_pool
from vyos.accel_ppp_util import get_pools_in_order
from vyos import ConfigError
from vyos import airbag
from vyos.vpp.control_vpp import VPPControl

airbag.enable()

pppoe_conf = r'/run/accel-pppd/pppoe.conf'
pppoe_chap_secrets = r'/run/accel-pppd/pppoe.chap-secrets'
systemd_service = 'accel-ppp@pppoe.service'
iid_secret_min_len = 16
iid_secret_max_len = 128


def _is_safe_ascii_secret(value):
    # Restrict to ASCII printable non-whitespace characters.
    return value.isascii() and all(
        ch.isprintable() and not ch.isspace() for ch in value
    )


def _is_valid_iid_secret(value):
    return iid_secret_min_len <= len(
        value
    ) <= iid_secret_max_len and _is_safe_ascii_secret(value)


def base_ifname(ifname):
    # Get the base interface name without VLAN
    return ifname.split('.')[0]


def vlan_in_ranges(vlan_id, vlan_ranges):
    """
    Check if a VLAN ID is in the PPPoE "vlan" option.
    Values are single IDs ("100") or ranges ("100-200")
    """
    for vlan_range in vlan_ranges:
        start, _, end = vlan_range.partition('-')
        if int(start) <= int(vlan_id) <= int(end or start):
            return True
    return False


def get_vif_ids(conf, ifname, effective=False):
    """
    Return the VLAN IDs configured on a VPP interface. It is a VPP bond
    or an ethernet (VPP accepts only these). Only configured VLANs exist
    in VPP ("vlan-mon" is not supported on VPP)
    """
    if ifname.startswith('vppbond'):
        path = ['interfaces', 'vpp', 'bonding', ifname]
    else:
        path = ['interfaces', 'ethernet', ifname]
    list_nodes = conf.list_effective_nodes if effective else conf.list_nodes
    # The PPPoE range regex matches vif and vif-s names. A VPP bond has no vif-s
    return list_nodes(path + ['vif']) + list_nodes(path + ['vif-s'])


def get_vpp_cp_interfaces(conf, interfaces, effective=False):
    """
    Return the Linux interfaces PPPoE listens on in VPP. VPP sends tagged
    packets to the VLAN interface, not to the parent, so with a VLAN range
    every configured VLAN in the range is listed.
    effective=True uses the VLANs of the running config. "interfaces" is
    always the new PPPoE config: its changes restart PPPoE anyway
    """
    result = []
    for ifname, iface_conf in interfaces.items():
        if 'vpp_cp' not in iface_conf:
            continue
        if 'vlan' not in iface_conf:
            result.append(ifname)
            continue
        result.extend(
            f'{ifname}.{vlan_id}'
            for vlan_id in get_vif_ids(conf, ifname, effective)
            if vlan_in_ranges(vlan_id, iface_conf['vlan'])
        )
        # With a VLAN range, the parent listens only with "combined"
        if 'combined' in iface_conf:
            result.append(ifname)
    # Remove duplicates: a VLAN can be listed by name and be in a range too
    return list(dict.fromkeys(result))


def vpp_bond_rebuilt(conf, bond):
    """
    Check if a VPP bond was added, deleted or created again. The bond script
    creates it again when mode, hash-policy or mac changes
    """
    bond_path = ['interfaces', 'vpp', 'bonding', bond]
    if conf.exists(bond_path) != conf.exists_effective(bond_path):
        return True
    changed = node_changed(
        conf, bond_path, recursive=True, expand_nodes=Diff.ADD | Diff.DELETE
    )
    return any(option in changed for option in ('mode', 'hash-policy', 'mac'))


def vpp_missing_interface(vpp, ifnames):
    """Return the first interface linux-cp has not paired in VPP, or None"""
    paired = {pair['kernel_name'] for pair in vpp.lcp_pairs_list()}
    return next((ifname for ifname in ifnames if ifname not in paired), None)


def convert_pado_delay(pado_delay):
    new_pado_delay = {'delays_without_sessions': [], 'delays_with_sessions': []}
    for delay, sessions in pado_delay.items():
        if not sessions:
            new_pado_delay['delays_without_sessions'].append(delay)
        else:
            new_pado_delay['delays_with_sessions'].append(
                (delay, int(sessions['sessions']))
            )
    return new_pado_delay


def get_config(config=None):
    if config:
        conf = config
    else:
        conf = Config()
    base = ['service', 'pppoe-server']

    # retrieve common dictionary keys
    pppoe = get_accel_dict(conf, base, pppoe_chap_secrets)

    vpp_interface_base = ['vpp', 'settings', 'interface']
    vpp_bond_interface_base = ['interfaces', 'vpp', 'bonding']
    if conf.exists(vpp_interface_base) and is_systemd_service_active('vpp.service'):
        # Sync PPPoE mappings while VPP runs, even if PPPoE uses no VPP
        # interface: old mappings must be deleted
        pppoe['vpp_running'] = {}
        vpp_ifaces = conf.list_nodes(vpp_interface_base) + conf.list_nodes(
            vpp_bond_interface_base
        )
        for interface in pppoe.get('interface', {}):
            if base_ifname(interface) in vpp_ifaces:
                pppoe['interface'][interface]['vpp_cp'] = {}

    interfaces = pppoe.get('interface', {})
    pppoe['vpp_cp_interfaces'] = get_vpp_cp_interfaces(conf, interfaces)
    # verify() shows a warning: nobody can connect on these VLAN ranges
    pppoe['vpp_cp_empty_vlan_ranges'] = [
        ifname
        for ifname, iface_conf in interfaces.items()
        if 'vpp_cp' in iface_conf
        and 'vlan' in iface_conf
        and not any(
            vlan_in_ranges(vlan_id, iface_conf['vlan'])
            for vlan_id in get_vif_ids(conf, ifname)
        )
    ]

    if not conf.exists(base):
        pppoe['remove'] = True
        return pppoe

    if dict_search('client_ip_pool', pppoe):
        # Multiple named pools require ordered values T5099
        pppoe['ordered_named_pools'] = get_pools_in_order(
            dict_search('client_ip_pool', pppoe)
        )

    if dict_search('pado_delay', pppoe):
        pado_delay = dict_search('pado_delay', pppoe)
        pppoe['pado_delay'] = convert_pado_delay(pado_delay)

    # reload-or-restart is not implemented in accel-ppp
    # use this workaround until it will be implemented
    # https://phabricator.accel-ppp.org/T3
    changed_vpp_ifaces = node_changed(
        conf, vpp_interface_base, expand_nodes=Diff.DELETE | Diff.ADD
    )
    # VPP bonds the PPPoE server listens on
    pppoe_bonds = {base_ifname(i) for i in interfaces if i.startswith('vppbond')}
    effective_vpp_cp_interfaces = get_vpp_cp_interfaces(
        conf, interfaces, effective=True
    )
    rebuilt_bonds = {bond for bond in pppoe_bonds if vpp_bond_rebuilt(conf, bond)}
    # Interfaces that must be in VPP before accel-ppp restarts: new ones and
    # those of a rebuilt VPP bond
    pppoe['vpp_cp_changed'] = [
        iface
        for iface in pppoe['vpp_cp_interfaces']
        if iface not in effective_vpp_cp_interfaces
        or base_ifname(iface) in rebuilt_bonds
    ]
    conditions = [
        is_node_changed(conf, base + ['client-ip-pool']),
        is_node_changed(conf, base + ['client-ipv6-pool']),
        is_node_changed(conf, base + ['interface']),
        is_node_changed(conf, base + ['authentication', 'radius']),
        is_node_changed(conf, base + ['authentication', 'mode']),
        is_node_changed(conf, base + ['authentication', 'protocols']),
        # IPv6 peer IID mode/secret affect negotiated session state.
        # Restart is required to force existing sessions to re-negotiate.
        is_node_changed(conf, base + ['ppp-options', 'ipv6-peer-interface-id']),
        is_node_changed(conf, base + ['ppp-options', 'ipv6-peer-interface-id-secret']),
        # An ethernet PPPoE listens on was added to or removed from VPP:
        # "vpp-cp" is turned on or off for it
        any(base_ifname(iface) in changed_vpp_ifaces for iface in interfaces),
        # A VPP bond PPPoE listens on was added, deleted or created again
        bool(rebuilt_bonds),
        # accel-ppp-ng finds "re:" interfaces only at start: restart if a VLAN
        # PPPoE listens on was added or deleted. A VLAN created again with the
        # same name is picked up from its link events
        set(effective_vpp_cp_interfaces) != set(pppoe['vpp_cp_interfaces']),
    ]
    if any(conditions):
        pppoe.update({'restart_required': {}})
    pppoe['server_type'] = 'pppoe'
    return pppoe


def verify_pado_delay(pppoe):
    if 'pado_delay' in pppoe:
        pado_delay = pppoe['pado_delay']

        delays_without_sessions = pado_delay['delays_without_sessions']
        if 'disable' in delays_without_sessions:
            raise ConfigError(
                'Number of sessions must be specified for "pado-delay disable"'
            )

        if len(delays_without_sessions) > 1:
            raise ConfigError(
                f'Cannot add more then ONE pado-delay without sessions, '
                f'but {len(delays_without_sessions)} were set'
            )

        if 'disable' in [delay[0] for delay in pado_delay['delays_with_sessions']]:
            # need to sort delays by sessions to verify if there is no delay
            # for sessions after disabling
            sorted_pado_delay = sorted(
                pado_delay['delays_with_sessions'], key=lambda k_v: k_v[1]
            )
            last_delay = sorted_pado_delay[-1]

            if last_delay[0] != 'disable':
                raise ConfigError(
                    f'Cannot add pado-delay after disabled sessions, but '
                    f'"pado-delay {last_delay[0]} sessions {last_delay[1]}" was set'
                )


def verify(pppoe):
    if 'remove' in pppoe:
        return None

    verify_accel_ppp_authentication(pppoe)
    verify_accel_ppp_ip_pool(pppoe)
    verify_accel_ppp_name_servers(pppoe)
    verify_accel_ppp_wins_servers(pppoe)
    verify_pado_delay(pppoe)

    peer_id_mode = dict_search('ppp_options.ipv6_peer_interface_id', pppoe)
    peer_id_secret = dict_search('ppp_options.ipv6_peer_interface_id_secret', pppoe)
    if peer_id_mode == 'calling-sid':
        if not peer_id_secret:
            raise ConfigError(
                'ppp-options ipv6-peer-interface-id calling-sid requires ipv6-peer-interface-id-secret'
            )
        if not _is_valid_iid_secret(peer_id_secret):
            raise ConfigError(
                f'ppp-options ipv6-peer-interface-id-secret must be {iid_secret_min_len} to '
                f'{iid_secret_max_len} printable non-whitespace ASCII characters'
            )

    if 'interface' not in pppoe:
        raise ConfigError('At least one listen interface must be defined!')

    # Check is interface exists in the system
    for interface, interface_config in pppoe['interface'].items():
        # Interfaces integrated with the control-plane in VPP must exist in the system
        warning_only = 'vpp_cp' not in interface_config
        if '.' in interface:
            verify_interface_func = verify_virtual_interface_exists
        else:
            verify_interface_func = verify_interface_exists
        verify_interface_func(pppoe, interface, warning_only=warning_only)

        if 'vlan_mon' in interface_config and 'vpp_cp' in interface_config:
            raise ConfigError(
                f'Cannot set option "vlan-mon": interface {interface} is integrated with control-plane!'
            )

        if 'vlan_mon' in interface_config and not 'vlan' in interface_config:
            raise ConfigError('Option "vlan-mon" requires "vlan" to be set!')

    for interface in pppoe.get('vpp_cp_empty_vlan_ranges', []):
        Warning(
            f'None of the VLANs configured on {interface} is in its PPPoE '
            '"vlan" range: PPPoE server will not accept connections there!'
        )

    # A restart disconnects all subscribers: do not restart for an interface
    # that is missing in VPP
    if (
        'vpp_running' in pppoe
        and pppoe.get('vpp_cp_changed')
        and is_systemd_service_active(systemd_service)
    ):
        vpp = VPPControl()
        ifnames = pppoe['vpp_cp_changed']
        # linux-cp adds a new VLAN to VPP shortly after the kernel
        if not wait_for(
            lambda: vpp_missing_interface(vpp, ifnames) is None,
            interval=0.5,
            timeout=5,
        ):
            ifname = vpp_missing_interface(vpp, ifnames)
            if ifname:
                kind = 'VLAN interface' if '.' in ifname else 'Interface'
                raise ConfigError(
                    f'{kind} {ifname} not found in VPP: '
                    'PPPoE server cannot listen on it!'
                )

    return None


def generate(pppoe):
    if 'remove' in pppoe:
        return None

    render(pppoe_conf, 'accel-ppp/pppoe.config.j2', pppoe)

    if dict_search('authentication.mode', pppoe) == 'local':
        render(
            pppoe_chap_secrets,
            'accel-ppp/chap-secrets.config_dict.j2',
            pppoe,
            permission=0o640,
        )
    return None


def apply(pppoe):
    if 'remove' in pppoe:
        # PPPoE server deleted: remove all PPPoE mappings from VPP
        if 'vpp_running' in pppoe:
            VPPControl().sync_pppoe_mappings([])
        call(f'systemctl stop {systemd_service}')
        for file in [pppoe_conf, pppoe_chap_secrets]:
            if os.path.exists(file):
                os.unlink(file)
        return None

    if 'restart_required' in pppoe:
        call(f'systemctl restart {systemd_service}')
    else:
        call(f'systemctl reload-or-restart {systemd_service}')

    # A PPPoE mapping sends PPPoE packets from a VPP interface to its Linux
    # interface, where accel-ppp-ng listens. Only missing mappings are added
    # and old ones deleted, so connected subscribers are not affected
    if 'vpp_running' in pppoe:
        VPPControl().sync_pppoe_mappings(pppoe['vpp_cp_interfaces'])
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
