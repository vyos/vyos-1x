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
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
import re
import sys
import typing

from hurry import filesize
from re import split as re_split
from tabulate import tabulate

from vyos.utils.convert import convert_data
from vyos.utils.convert import seconds_to_human
from vyos.utils.process import cmdl
from vyos.configquery import ConfigTreeQuery
from vyos.base import Warning

import vyos.opmode
import vyos.ipsec


def _convert(text):
    return int(text) if text.isdigit() else text.lower()


def _alphanum_key(key):
    return [_convert(c) for c in re_split('([0-9]+)', str(key))]


def _get_raw_data_sas():
    try:
        get_sas = vyos.ipsec.get_vici_sas()
        sas = convert_data(get_sas)
        return sas
    except vyos.ipsec.ViciInitiateError as err:
        raise vyos.opmode.UnconfiguredSubsystem(err)


def _get_output_swanctl_sas_from_list(ra_output_list: list) -> str:
    """
    Template for output for VICI
    Inserts \n after each IKE SA
    :param ra_output_list: IKE SAs list
    :type ra_output_list: list
    :return: formatted string
    :rtype: str
    """
    output = ''
    for sa_val in ra_output_list:
        for sa in sa_val.values():
            swanctl_output: str = cmdl(['swanctl', '-l', '--ike-id', str(sa["uniqueid"])], sudo=True)
        output = f'{output}{swanctl_output}\n\n'
    return output


def _get_formatted_output_sas(sas):
    sa_data = []
    for sa in sas:
        for parent_sa in sa.values():
            # create an item for each child-sa
            for child_sa in parent_sa.get('child-sas', {}).values():
                # prepare a list for output data
                sa_out_name = sa_out_state = sa_out_uptime = sa_out_bytes = (
                    sa_out_packets
                ) = sa_out_remote_addr = sa_out_remote_id = sa_out_proposal = 'N/A'

                # collect raw data
                sa_name = child_sa.get('name')
                sa_state = child_sa.get('state')
                sa_uptime = child_sa.get('install-time')
                sa_bytes_in = child_sa.get('bytes-in')
                sa_bytes_out = child_sa.get('bytes-out')
                sa_packets_in = child_sa.get('packets-in')
                sa_packets_out = child_sa.get('packets-out')
                sa_remote_addr = parent_sa.get('remote-host')
                sa_remote_id = parent_sa.get('remote-id')
                sa_proposal_encr_alg = child_sa.get('encr-alg')
                sa_proposal_integ_alg = child_sa.get('integ-alg')
                sa_proposal_encr_keysize = child_sa.get('encr-keysize')
                sa_proposal_dh_group = child_sa.get('dh-group')

                # format data to display
                if sa_name:
                    sa_out_name = sa_name
                if sa_state:
                    if sa_state == 'INSTALLED':
                        sa_out_state = 'up'
                    else:
                        sa_out_state = 'down'
                if sa_uptime:
                    sa_out_uptime = seconds_to_human(sa_uptime)
                if sa_bytes_in and sa_bytes_out:
                    bytes_in = filesize.size(int(sa_bytes_in))
                    bytes_out = filesize.size(int(sa_bytes_out))
                    sa_out_bytes = f'{bytes_in}/{bytes_out}'
                if sa_packets_in and sa_packets_out:
                    packets_in = filesize.size(int(sa_packets_in), system=filesize.si)
                    packets_out = filesize.size(int(sa_packets_out), system=filesize.si)
                    packets_str = f'{packets_in}/{packets_out}'
                    sa_out_packets = re.sub(r'B', r'', packets_str)
                if sa_remote_addr:
                    sa_out_remote_addr = sa_remote_addr
                if sa_remote_id:
                    sa_out_remote_id = sa_remote_id
                # format proposal
                if sa_proposal_encr_alg:
                    sa_out_proposal = sa_proposal_encr_alg
                if sa_proposal_encr_keysize:
                    sa_proposal_encr_keysize_str = sa_proposal_encr_keysize
                    sa_out_proposal = (
                        f'{sa_out_proposal}_{sa_proposal_encr_keysize_str}'
                    )
                if sa_proposal_integ_alg:
                    sa_proposal_integ_alg_str = sa_proposal_integ_alg
                    sa_out_proposal = f'{sa_out_proposal}/{sa_proposal_integ_alg_str}'
                if sa_proposal_dh_group:
                    sa_proposal_dh_group_str = sa_proposal_dh_group
                    sa_out_proposal = f'{sa_out_proposal}/{sa_proposal_dh_group_str}'

                # add a new item to output data
                sa_data.append(
                    [
                        sa_out_name,
                        sa_out_state,
                        sa_out_uptime,
                        sa_out_bytes,
                        sa_out_packets,
                        sa_out_remote_addr,
                        sa_out_remote_id,
                        sa_out_proposal,
                    ]
                )

    headers = [
        'Connection',
        'State',
        'Uptime',
        'Bytes In/Out',
        'Packets In/Out',
        'Remote address',
        'Remote ID',
        'Proposal',
    ]
    sa_data = sorted(sa_data, key=_alphanum_key)
    output = tabulate(sa_data, headers)
    return output


# Connections block


def _get_convert_data_connections():
    try:
        get_connections = vyos.ipsec.get_vici_connections()
        connections = convert_data(get_connections)
        return connections
    except vyos.ipsec.ViciInitiateError as err:
        raise vyos.opmode.UnconfiguredSubsystem(err)


def _get_parent_sa_proposal(connection_name: str, data: list) -> dict:
    """Get parent SA proposals by connection name
    if connections not in the 'down' state

    Args:
        connection_name (str): Connection name
        data (list): List of current SAs from vici

    Returns:
        str: Parent SA connection proposal
             AES_CBC/256/HMAC_SHA2_256_128/MODP_1024
    """
    if not data:
        return {}
    for sa in data:
        # check if parent SA exist
        if connection_name not in sa.keys():
            continue
        if 'encr-alg' in sa[connection_name]:
            encr_alg = sa.get(connection_name, '').get('encr-alg')
            cipher = encr_alg.split('_')[0]
            mode = encr_alg.split('_')[1]
            encr_keysize = sa.get(connection_name, '').get('encr-keysize')
            integ_alg = sa.get(connection_name, '').get('integ-alg')
            # prf_alg = sa.get(connection_name, '').get('prf-alg')
            dh_group = sa.get(connection_name, '').get('dh-group')
            proposal = {
                'cipher': cipher,
                'mode': mode,
                'key_size': encr_keysize,
                'hash': integ_alg,
                'dh': dh_group,
            }
            return proposal
        return {}


def _get_parent_sa_state(connection_name: str, data: list) -> str:
    """Get parent SA state by connection name

    Args:
        connection_name (str): Connection name
        data (list): List of current SAs from vici

    Returns:
        Parent SA connection state
    """
    ike_state = 'down'
    if not data:
        return ike_state
    for sa in data:
        # check if parent SA exist
        for connection, connection_conf in sa.items():
            if connection_name != connection:
                continue
            if connection_conf['state'].lower() == 'established':
                ike_state = 'up'
    return ike_state

def _get_parent_ppk_state(connection_name: str, data: list) -> str:
    """Get paren PPK state by connection name

    Args:
        connection_name (str): Connection name
        data (list): List of current SAs from vici

    Returns:
        Parent PPK state
    """
    ppk_state = 'no'
    if not data:
        return ppk_state
    for sa in data:
        # check if parent PPK exists
        for connection, connection_conf in sa.items():
            if connection_name != connection:
                continue
            if 'ppk' in connection_conf and connection_conf['ppk'].lower() == 'yes':
                ppk_state = 'yes'
    return ppk_state


def _get_child_sa_state(
    connection_name: str, tunnel_name: str, data: list, mode: str
) -> str:
    """Get child SA state by connection and tunnel name

    Args:
        connection_name (str): Connection name
        tunnel_name (str): Tunnel name
        data (list): List of current SAs from vici
        mode (str): Mode of child from vici list_connections

    Returns:
        str: `up` if child SA state is 'installed' or child is passthrough
             otherwise `down`
    """
    # passthrough child (trap mode) has 'PASS' mode and is always up,
    # but has no sa, so is not present in list_sas (data)
    if mode == 'PASS':
        return 'up'
    child_sa = 'down'
    if not data:
        return child_sa
    for sa in data:
        # check if parent SA exist
        if connection_name not in sa.keys():
            continue
        child_sas = sa[connection_name]['child-sas']
        # Get all child SA states
        # there can be multiple SAs per tunnel
        child_sa_states = [
            v['state'] for k, v in child_sas.items() if v['name'] == tunnel_name
        ]
        return 'up' if 'INSTALLED' in child_sa_states else child_sa


def _get_child_sa_info(connection_name: str, tunnel_name: str, data: list) -> dict:
    """Get child SA installed info by connection and tunnel name

    Args:
        connection_name (str): Connection name
        tunnel_name (str): Tunnel name
        data (list): List of current SAs from vici

    Returns:
        dict: Info of the child SA in the dictionary format
    """
    for sa in data:
        # check if parent SA exist
        if connection_name not in sa.keys():
            continue
        child_sas = sa[connection_name]['child-sas']
        # Get all child SA data
        # Skip temp SA name (first key), get only SA values as dict
        # {'OFFICE-B-tunnel-0-46': {'name': 'OFFICE-B-tunnel-0'}...}
        # i.e get all data after 'OFFICE-B-tunnel-0-46'
        child_sa_info = [
            v
            for k, v in child_sas.items()
            if 'name' in v and v['name'] == tunnel_name and v['state'] == 'INSTALLED'
        ]
        return child_sa_info[-1] if child_sa_info else {}


def _get_child_sa_proposal(child_sa_data: dict) -> dict:
    if child_sa_data and 'encr-alg' in child_sa_data:
        encr_alg = child_sa_data.get('encr-alg')
        cipher = encr_alg.split('_')[0]
        mode = encr_alg.split('_')[1]
        key_size = child_sa_data.get('encr-keysize')
        integ_alg = child_sa_data.get('integ-alg')
        dh_group = child_sa_data.get('dh-group')
        proposal = {
            'cipher': cipher,
            'mode': mode,
            'key_size': key_size,
            'hash': integ_alg,
            'dh': dh_group,
        }
        return proposal
    return {}


def _get_raw_data_connections(list_connections: list, list_sas: list) -> list:
    """Get configured VPN IKE connections and IPsec states

    Args:
        list_connections (list): List of configured connections from vici
        list_sas (list): List of current SAs from vici

    Returns:
        list: List and status of IKE/IPsec connections/tunnels
    """
    base_dict = []
    for connections in list_connections:
        base_list = {}
        for connection, conn_conf in connections.items():
            base_list['ike_connection_name'] = connection
            base_list['ike_connection_state'] = _get_parent_sa_state(
                connection, list_sas
            )
            base_list['ike_remote_address'] = conn_conf['remote_addrs']
            base_list['ike_proposal'] = _get_parent_sa_proposal(connection, list_sas)
            base_list['local_id'] = conn_conf.get('local-1', '').get('id')
            base_list['remote_id'] = conn_conf.get('remote-1', '').get('id')
            base_list['version'] = conn_conf.get('version', 'IKE')
            if conn_conf.get('ppk_id'):
                if conn_conf.get('ppk_required') == 'yes':
                    base_list['ppk'] = 'req/' + _get_parent_ppk_state(
                        connection, list_sas
                    )
                else:
                    base_list['ppk'] = 'opt/' + _get_parent_ppk_state(
                        connection, list_sas
                    )
            else:
                base_list['ppk'] = 'none/' + _get_parent_ppk_state(connection, list_sas)
            base_list['children'] = []
            children = conn_conf['children']
            for tunnel, tun_options in children.items():
                mode = tun_options.get('mode')
                state = _get_child_sa_state(connection, tunnel, list_sas, mode)
                local_ts = tun_options.get('local-ts')
                remote_ts = tun_options.get('remote-ts')
                dpd_action = tun_options.get('dpd_action')
                close_action = tun_options.get('close_action')
                sa_info = _get_child_sa_info(connection, tunnel, list_sas)
                esp_proposal = _get_child_sa_proposal(sa_info)
                base_list['children'].append(
                    {
                        'name': tunnel,
                        'state': state,
                        'local_ts': local_ts,
                        'remote_ts': remote_ts,
                        'dpd_action': dpd_action,
                        'close_action': close_action,
                        'sa': sa_info,
                        'esp_proposal': esp_proposal,
                    }
                )
        base_dict.append(base_list)
    return base_dict


def _get_raw_connections_summary(list_conn, list_sas):
    import jmespath

    data = _get_raw_data_connections(list_conn, list_sas)
    match = '[*].children[]'
    child = jmespath.search(match, data)
    tunnels_down = len([k for k in child if k['state'] == 'down'])
    tunnels_up = len([k for k in child if k['state'] == 'up'])
    tun_dict = {
        'tunnels': child,
        'total': len(child),
        'down': tunnels_down,
        'up': tunnels_up,
    }
    return tun_dict


def _get_formatted_output_connections(data):
    from tabulate import tabulate

    connections = []
    for entry in data:
        ike_name = entry['ike_connection_name']
        ike_state = entry['ike_connection_state']
        conn_type = entry.get('version', 'IKE')
        remote_addrs = ','.join(entry['ike_remote_address'])
        local_ts, remote_ts = '-', '-'
        local_id = entry['local_id']
        remote_id = entry['remote_id']
        proposal = '-'
        if entry.get('ike_proposal'):
            proposal = (
                f'{entry["ike_proposal"]["cipher"]}_'
                f'{entry["ike_proposal"]["mode"]}/'
                f'{entry["ike_proposal"]["key_size"]}/'
                f'{entry["ike_proposal"]["hash"]}/'
                f'{entry["ike_proposal"]["dh"]}'
            )
        ppk = entry['ppk']

        connections.append(
            [
                ike_name,
                ike_state,
                conn_type,
                remote_addrs,
                local_ts,
                remote_ts,
                local_id,
                remote_id,
                proposal,
                ppk,
            ]
        )
        for tun in entry['children']:
            tun_name = tun.get('name')
            tun_state = tun.get('state')
            conn_type = 'IPsec'
            local_ts = '\n'.join(tun.get('local_ts'))
            remote_ts = '\n'.join(tun.get('remote_ts'))
            proposal = '-'
            if tun.get('esp_proposal'):
                proposal = (
                    f'{tun["esp_proposal"]["cipher"]}_'
                    f'{tun["esp_proposal"]["mode"]}/'
                    f'{tun["esp_proposal"]["key_size"]}/'
                    f'{tun["esp_proposal"]["hash"]}/'
                    f'{tun["esp_proposal"]["dh"]}'
                )
            ppk = '-'
            connections.append(
                [
                    tun_name,
                    tun_state,
                    conn_type,
                    remote_addrs,
                    local_ts,
                    remote_ts,
                    local_id,
                    remote_id,
                    proposal,
                    ppk,
                ]
            )
    connection_headers = [
        'Connection',
        'State',
        'Type',
        'Remote address',
        'Local TS',
        'Remote TS',
        'Local id',
        'Remote id',
        'Proposal',
        'PPK',
    ]
    output = (
        'PPK Codes: none - Not Configured, opt - PPK is Optional, req - PPK is required, no - PPK not negotiated, yes - PPK negotiated\n'
        + tabulate(connections, connection_headers, numalign='left')
    )
    return output


# Connections block end


def _get_childsa_id_list(ike_sas: list) -> list:
    """
    Generate list of CHILD SA ids based on list of OrderingDict
    which is returned by vici
    :param ike_sas: list of IKE SAs generated by vici
    :type ike_sas: list
    :return: list of IKE SAs ids
    :rtype: list
    """
    list_childsa_id: list = []
    for ike in ike_sas:
        for ike_sa in ike.values():
            for child_sa in ike_sa['child-sas'].values():
                list_childsa_id.append(child_sa['uniqueid'].decode('ascii'))
    return list_childsa_id


def _get_con_childsa_name_list(
    ike_sas: list, filter_dict: typing.Optional[dict] = None
) -> list:
    """
    Generate list of names of CHILD SAs which can be initiated (passthrough
    and drop children are skipped) based on list of OrderingDict
    which is returned by vici
    :param ike_sas: list of IKE SAs connections generated by vici
    :type ike_sas: list
    :param filter_dict: dict of filter options
    :type filter_dict: dict
    :return: list of IKE SAs name
    :rtype: list
    """

    _non_negotiable_child_modes = ('PASS', 'DROP')

    def _is_negotiable_child(child_conf: dict) -> bool:
        """Check if a CHILD_SA from vici list-conns is negotiated with the peer"""

        mode = child_conf.get('mode', b'')
        if isinstance(mode, bytes):
            mode = mode.decode()
        return mode.upper() not in _non_negotiable_child_modes

    list_childsa_name: list = []
    for ike in ike_sas:
        for ike_name, ike_values in ike.items():
            for sa, sa_values in ike_values['children'].items():

                # T9710: trap-only passthrough/drop children must not be listed
                if not _is_negotiable_child(sa_values):
                    continue

                if filter_dict:
                    if filter_dict.items() <= sa_values.items():
                        list_childsa_name.append(sa)
                else:
                    list_childsa_name.append(sa)
    return list_childsa_name


def _get_all_sitetosite_peers_name_list() -> list:
    """
    Return site-to-site peers configuration
    :return: site-to-site peers configuration
    :rtype: list
    """
    conf: ConfigTreeQuery = ConfigTreeQuery()
    config_path = ['vpn', 'ipsec', 'site-to-site', 'peer']
    peers_config = conf.get_config_dict(
        config_path,
        key_mangling=('-', '_'),
        get_first_key=True,
        no_tag_node_value_mangle=True,
    )
    peers_list: list = []
    for name in peers_config:
        peers_list.append(name)
    return peers_list


def _get_tunnel_sw_format(peer: str, tunnel: str) -> str:
    """
    Convert tunnel to Strongwan format of CHILD_SA
    :param peer: Peer name (IKE_SA)
    :type peer: str
    :param tunnel: tunnel tag (CHILD_SA), 'vti' or 'vti6'
    :type tunnel: str
    :return: Converted tunnel name (CHILD_SA)
    :rtype: str
    """
    tunnel_sw = None
    if tunnel:
        # the configuration is only needed for 'vti' and 'vti6': a peer with
        # tunnels has no VTI child SAs, there 'vti' is a tunnel tag
        peer_config = None
        if tunnel in ('vti', 'vti6'):
            peer_config = _get_sitetosite_peer_config(peer)
        if peer_config is not None and 'tunnel' not in peer_config:
            tunnel_sw = f'{peer}-{tunnel}'
        else:
            # the tag of a tunnel is any text, numbers are only the usual case
            tunnel_sw = f'{peer}-tunnel-{tunnel}'
    return tunnel_sw


def _get_tunnel_sw_names(peer: str, tunnel: typing.Optional[str]) -> list:
    """
    Get all CHILD_SA names of a tunnel. A VTI peer has a second CHILD_SA for
    IPv6 if its traffic-selector is split by address family.
    :param peer: Peer name (IKE_SA)
    :type peer: str
    :param tunnel: tunnel tag (CHILD_SA), 'vti' or 'vti6'
    :type tunnel: str
    :return: list of CHILD_SA names, empty if tunnel is None
    :rtype: list
    """
    tunnel_sw = _get_tunnel_sw_format(peer, tunnel)
    if not tunnel_sw:
        return []
    if tunnel_sw == f'{peer}-vti':
        return [tunnel_sw, f'{peer}-vti6']
    return [tunnel_sw]


def _initiate_childsas(peer: str, childsa_names: list) -> None:
    """
    Initiate each CHILD_SA on its own, so that a failure on one of them does
    not keep the others down. The first failure is raised after all of them
    were tried (vyos.ipsec.ViciCommandError or vyos.ipsec.ViciInitiateError).
    :param peer: Peer name (IKE_SA)
    :type peer: str
    :param childsa_names: CHILD_SA names
    :type childsa_names: list
    """
    first_error = None
    for name in childsa_names:
        try:
            vyos.ipsec.vici_initiate_all_child_sa_by_ike(peer, [name])
        except (vyos.ipsec.ViciCommandError, vyos.ipsec.ViciInitiateError) as err:
            first_error = first_error or err
    if first_error:
        raise first_error


def _initiate_peer_with_childsas(
    peer: str, tunnel: typing.Optional[str] = None
) -> None:
    """
    Initiate IPSEC peer SAs by vici.
    If tunnel is None it initiates all peers tunnels
    :param peer: Peer name (IKE_SA)
    :type peer: str
    :param tunnel: tunnel tag (CHILD_SA), 'vti' or 'vti6'
    :type tunnel: str
    :raises vyos.opmode.Error: no CHILD_SA of that name, or a failed initiation
    """
    tunnel_sw = _get_tunnel_sw_format(peer, tunnel)
    try:
        con_list: list = vyos.ipsec.get_vici_connection_by_name(peer)
        if not con_list:
            raise vyos.opmode.IncorrectValue(
                f"Peer's {peer} SA(s) not loaded. Initiation was failed"
            )
        childsa_name_list: list = _get_con_childsa_name_list(con_list)

        if not tunnel_sw:
            _initiate_childsas(peer, childsa_name_list)
            print(f'Peer {peer} initiate result: success')
            return

        tunnel_sw_names = [
            name
            for name in _get_tunnel_sw_names(peer, tunnel)
            if name in childsa_name_list
        ]
        if tunnel_sw_names:
            _initiate_childsas(peer, tunnel_sw_names)
            print(f'Peer {peer} tunnel {tunnel} initiate result: success')
            return

        raise vyos.opmode.IncorrectValue(f'Peer {peer} SA {tunnel} not found, aborting')

    except vyos.ipsec.ViciInitiateError as err:
        raise vyos.opmode.UnconfiguredSubsystem(err)
    except vyos.ipsec.ViciCommandError as err:
        raise vyos.opmode.IncorrectValue(err)


def _terminate_peer(peer: str, tunnel: typing.Optional[str] = None) -> None:
    """
    Terminate IPSEC peer SAs by vici.
    If tunnel is None it terminates all peers tunnels
    :param peer: Peer name (IKE_SA)
    :type peer: str
    :param tunnel: tunnel tag (CHILD_SA), 'vti' or 'vti6'
    :type tunnel: str
    :raises vyos.opmode.Error: the first failure, after every CHILD_SA of the tunnel was tried
    """
    try:
        # without a tunnel the IKE SA ends, else each CHILD_SA of the tunnel is checked
        names = _get_tunnel_sw_names(peer, tunnel) if tunnel else [None]
        sas_found = False
        terminated = False
        terminate_error = None
        for name in names:
            try:
                sa_list: list = vyos.ipsec.get_vici_sas_by_name(peer, name)
                if not sa_list:
                    continue
                sas_found = True
                if tunnel and not _get_childsa_id_list(sa_list):
                    continue
                vyos.ipsec.terminate_vici_by_name(peer, name)
                terminated = True
            except (vyos.ipsec.ViciCommandError, vyos.ipsec.ViciInitiateError) as err:
                terminate_error = terminate_error or err  # try the other CHILD_SA too
        if terminate_error:
            raise terminate_error
        if terminated:
            label = f' tunnel {tunnel}' if tunnel else ''
            print(f'Peer {peer}{label} terminate result: success')
        elif sas_found:
            Warning(
                f'Peer {peer} tunnel {tunnel} SA is not initiated. Nothing to terminate'
            )
        else:
            Warning(f"Peer's {peer} SAs are not initiated. Nothing to terminate")

    except vyos.ipsec.ViciInitiateError as err:
        raise vyos.opmode.UnconfiguredSubsystem(err)
    except vyos.ipsec.ViciCommandError as err:
        raise vyos.opmode.IncorrectValue(err)


def reset_peer(peer: str, tunnel: typing.Optional[str] = None) -> None:
    """
    Reset IPSEC peer SAs.
    If tunnel is None it resets all peers tunnels
    :param peer: Peer name (IKE_SA)
    :type peer: str
    :param tunnel: tunnel tag (CHILD_SA), 'vti' or 'vti6'
    :type tunnel: str
    :raises vyos.opmode.Error: the first error of terminate or initiate, after both were tried
    """
    first_error = None
    try:
        _terminate_peer(peer, tunnel)
    except vyos.opmode.Error as err:
        first_error = err  # raised at the end, a terminated CHILD_SA must come back
    peer_config = _get_sitetosite_peer_config(peer)
    # initiate SAs only if 'connection-type=initiate', as at commit a disabled
    # peer, a peer named '@...' or without a remote address is not started
    if (
        peer_config['connection_type'] == 'initiate'
        and 'disable' not in peer_config
        and peer[0:1] != '@'
        and 'remote_address' in peer_config
        and 'any' not in peer_config['remote_address']
    ):
        try:
            _initiate_peer_with_childsas(peer, tunnel)
        except vyos.opmode.Error as err:
            first_error = first_error or err
    if first_error:
        raise first_error


def reset_all_peers() -> None:
    sitetosite_list = _get_all_sitetosite_peers_name_list()
    if sitetosite_list:
        for peer_name in sitetosite_list:
            try:
                reset_peer(peer_name)
            except vyos.opmode.IncorrectValue as err:
                print(err)
        print('Peers reset result: success')
    else:
        raise vyos.opmode.UnconfiguredSubsystem(
            'VPN IPSec site-to-site is not configured, aborting'
        )


def _get_ra_session_list_by_username(username: typing.Optional[str] = None):
    """
    Return list of remote-access IKE_SAs uniqueids
    :param username:
    :type username:
    :return:
    :rtype:
    """
    list_sa_id = []
    sa_list = _get_raw_data_sas()
    for sa_val in sa_list:
        for sa in sa_val.values():
            if 'remote-eap-id' in sa:
                if username:
                    if username == sa['remote-eap-id']:
                        list_sa_id.append(sa['uniqueid'])
                else:
                    list_sa_id.append(sa['uniqueid'])
    return list_sa_id


def reset_ra(username: typing.Optional[str] = None):
    # Reset remote-access ipsec sessions
    if username:
        list_sa_id = _get_ra_session_list_by_username(username)
    else:
        list_sa_id = _get_ra_session_list_by_username()
    if list_sa_id:
        vyos.ipsec.terminate_vici_ikeid_list(list_sa_id)


def reset_profile_dst(profile: str, tunnel: str, nbma_dst: str):
    if profile and tunnel and nbma_dst:
        ike_sa_name = f'dmvpn-{profile}-{tunnel}'
        try:
            # Get IKE SAs
            sa_list = convert_data(vyos.ipsec.get_vici_sas_by_name(ike_sa_name, None))
            if not sa_list:
                raise vyos.opmode.IncorrectValue(
                    f'SA(s) for profile {profile} tunnel {tunnel} not found, aborting'
                )
            sa_nbma_list = list(
                [
                    x
                    for x in sa_list
                    if ike_sa_name in x and x[ike_sa_name]['remote-host'] == nbma_dst
                ]
            )
            if not sa_nbma_list:
                raise vyos.opmode.IncorrectValue(
                    f'SA(s) for profile {profile} tunnel {tunnel} remote-host {nbma_dst} not found, aborting'
                )
            # terminate IKE SAs
            vyos.ipsec.terminate_vici_ikeid_list(
                list(
                    [
                        x[ike_sa_name]['uniqueid']
                        for x in sa_nbma_list
                        if ike_sa_name in x
                    ]
                )
            )
            print(
                f'Profile {profile} tunnel {tunnel} remote-host {nbma_dst} reset result: success'
            )
        except vyos.ipsec.ViciInitiateError as err:
            raise vyos.opmode.UnconfiguredSubsystem(err)
        except vyos.ipsec.ViciCommandError as err:
            raise vyos.opmode.IncorrectValue(err)


def reset_profile_all(profile: str, tunnel: str):
    if profile and tunnel:
        ike_sa_name = f'dmvpn-{profile}-{tunnel}'
        try:
            # Get IKE SAs
            sa_list: list = convert_data(
                vyos.ipsec.get_vici_sas_by_name(ike_sa_name, None)
            )
            if not sa_list:
                raise vyos.opmode.IncorrectValue(
                    f'SA(s) for profile {profile} tunnel {tunnel} not found, aborting'
                )
            # terminate IKE SAs
            vyos.ipsec.terminate_vici_by_name(ike_sa_name, None)
            print(f'Profile {profile} tunnel {tunnel} reset result: success')
        except vyos.ipsec.ViciInitiateError as err:
            raise vyos.opmode.UnconfiguredSubsystem(err)
        except vyos.ipsec.ViciCommandError as err:
            raise vyos.opmode.IncorrectValue(err)


def show_sa(raw: bool):
    sa_data = _get_raw_data_sas()
    if raw:
        return sa_data
    return _get_formatted_output_sas(sa_data)


def _get_output_sas_detail(ra_output_list: list) -> str:
    """
    Format all IKE SAs detail output
    :param ra_output_list: IKE SAs list
    :type ra_output_list: list
    :return: formatted RA IKE SAs detail output
    :rtype: str
    """
    return _get_output_swanctl_sas_from_list(ra_output_list)


def show_sa_detail(raw: bool):
    sa_data = _get_raw_data_sas()
    if raw:
        return sa_data
    return _get_output_sas_detail(sa_data)


def show_connections(raw: bool):
    list_conns = _get_convert_data_connections()
    list_sas = _get_raw_data_sas()
    if raw:
        return _get_raw_data_connections(list_conns, list_sas)

    connections = _get_raw_data_connections(list_conns, list_sas)
    return _get_formatted_output_connections(connections)


def show_connections_summary(raw: bool):
    list_conns = _get_convert_data_connections()
    list_sas = _get_raw_data_sas()
    if raw:
        return _get_raw_connections_summary(list_conns, list_sas)


def _get_ra_sessions(username: typing.Optional[str] = None) -> list:
    """
    Return list of remote-access IKE_SAs from VICI by username.
    If username unspecified, return all remote-access IKE_SAs
    :param username: Username of RA connection
    :type username: str
    :return: list of ra remote-access IKE_SAs
    :rtype: list
    """
    list_sa = []
    sa_list = _get_raw_data_sas()
    for conn in sa_list:
        for sa in conn.values():
            if 'remote-eap-id' in sa:
                if username:
                    if username == sa['remote-eap-id']:
                        list_sa.append(conn)
                else:
                    list_sa.append(conn)
    return list_sa


def _filter_ikesas(list_sa: list, filter_key: str, filter_value: str) -> list:
    """
    Filter IKE SAs by specifice key
    :param list_sa: list of IKE SAs
    :type list_sa: list
    :param filter_key: Filter Key
    :type filter_key: str
    :param filter_value: Filter Value
    :type filter_value: str
    :return: Filtered list of IKE SAs
    :rtype: list
    """
    filtered_sa_list = []
    for conn in list_sa:
        for sa in conn.values():
            if sa[filter_key] and sa[filter_key] == filter_value:
                filtered_sa_list.append(conn)
    return filtered_sa_list


def _get_last_installed_childsa(sa: dict) -> str:
    """
    Return name of last installed active Child SA
    :param sa: Dictionary with Child SAs
    :type sa: dict
    :return: Name of the Last installed active Child SA
    :rtype: str
    """
    child_sa_name = None
    child_sa_id = 0
    for sa_name, child_sa in sa['child-sas'].items():
        if child_sa['state'] == 'INSTALLED':
            if child_sa_id == 0 or int(child_sa['uniqueid']) > child_sa_id:
                child_sa_id = int(child_sa['uniqueid'])
                child_sa_name = sa_name
    return child_sa_name


def _get_formatted_ike_proposal(sa: dict) -> str:
    """
    Return IKE proposal string in format
    EncrALG-EncrKeySize/PFR/HASH/DH-GROUP
    :param sa: IKE SA
    :type sa: dict
    :return: IKE proposal string
    :rtype: str
    """
    proposal = ''
    proposal = f'{proposal}{sa["encr-alg"]}' if 'encr-alg' in sa else proposal
    proposal = f'{proposal}-{sa["encr-keysize"]}' if 'encr-keysize' in sa else proposal
    proposal = f'{proposal}/{sa["prf-alg"]}' if 'prf-alg' in sa else proposal
    proposal = f'{proposal}/{sa["integ-alg"]}' if 'integ-alg' in sa else proposal
    proposal = f'{proposal}/{sa["dh-group"]}' if 'dh-group' in sa else proposal
    return proposal


def _get_formatted_ipsec_proposal(sa: dict) -> str:
    """
    Return IPSec proposal string in format
    Protocol: EncrALG-EncrKeySize/HASH/PFS
    :param sa: Child SA
    :type sa: dict
    :return: IPSec proposal string
    :rtype: str
    """
    proposal = ''
    proposal = f'{proposal}{sa["protocol"]}' if 'protocol' in sa else proposal
    proposal = f'{proposal}:{sa["encr-alg"]}' if 'encr-alg' in sa else proposal
    proposal = f'{proposal}-{sa["encr-keysize"]}' if 'encr-keysize' in sa else proposal
    proposal = f'{proposal}/{sa["integ-alg"]}' if 'integ-alg' in sa else proposal
    proposal = f'{proposal}/{sa["dh-group"]}' if 'dh-group' in sa else proposal
    return proposal


def _get_output_ra_sas_detail(ra_output_list: list) -> str:
    """
    Format RA IKE SAs detail output
    :param ra_output_list: IKE SAs list
    :type ra_output_list: list
    :return: formatted RA IKE SAs detail output
    :rtype: str
    """
    return _get_output_swanctl_sas_from_list(ra_output_list)


def _get_formatted_output_ra_summary(ra_output_list: list):
    sa_data = []
    for conn in ra_output_list:
        for sa in conn.values():
            sa_id = sa['uniqueid'] if 'uniqueid' in sa else ''
            sa_username = sa['remote-eap-id'] if 'remote-eap-id' in sa else ''
            sa_protocol = f'IKEv{sa["version"]}' if 'version' in sa else ''
            sa_remotehost = sa['remote-host'] if 'remote-host' in sa else ''
            sa_remoteid = sa['remote-id'] if 'remote-id' in sa else ''
            sa_ike_proposal = _get_formatted_ike_proposal(sa)
            sa_tunnel_ip = sa['remote-vips'][0]
            child_sa_key = _get_last_installed_childsa(sa)
            if child_sa_key:
                child_sa = sa['child-sas'][child_sa_key]
                sa_ipsec_proposal = _get_formatted_ipsec_proposal(child_sa)
                sa_state = 'UP'
                sa_uptime = seconds_to_human(sa['established'])
            else:
                sa_ipsec_proposal = ''
                sa_state = 'DOWN'
                sa_uptime = ''
            sa_data.append(
                [
                    sa_id,
                    sa_username,
                    sa_protocol,
                    sa_state,
                    sa_uptime,
                    sa_tunnel_ip,
                    sa_remotehost,
                    sa_remoteid,
                    sa_ike_proposal,
                    sa_ipsec_proposal,
                ]
            )

    headers = [
        'Connection ID',
        'Username',
        'Protocol',
        'State',
        'Uptime',
        'Tunnel IP',
        'Remote Host',
        'Remote ID',
        'IKE Proposal',
        'IPSec Proposal',
    ]
    sa_data = sorted(sa_data, key=_alphanum_key)
    output = tabulate(sa_data, headers)
    return output


def show_ra_detail(
    raw: bool,
    username: typing.Optional[str] = None,
    conn_id: typing.Optional[str] = None,
):
    list_sa: list = _get_ra_sessions()
    if username:
        list_sa = _filter_ikesas(list_sa, 'remote-eap-id', username)
    elif conn_id:
        list_sa = _filter_ikesas(list_sa, 'uniqueid', conn_id)
    if not list_sa:
        raise vyos.opmode.IncorrectValue('No active connections found, aborting')
    if raw:
        return list_sa
    return _get_output_ra_sas_detail(list_sa)


def show_ra_summary(raw: bool):
    list_sa: list = _get_ra_sessions()
    if not list_sa:
        raise vyos.opmode.IncorrectValue('No active connections found, aborting')
    if raw:
        return list_sa
    return _get_formatted_output_ra_summary(list_sa)


# PSK block
def _get_raw_psk():
    conf: ConfigTreeQuery = ConfigTreeQuery()
    config_path = ['vpn', 'ipsec', 'authentication', 'psk']
    psk_config = conf.get_config_dict(
        config_path,
        key_mangling=('-', '_'),
        get_first_key=True,
        no_tag_node_value_mangle=True,
    )

    psk_list = []
    for psk, psk_data in psk_config.items():
        psk_data['psk'] = psk
        psk_list.append(psk_data)

    return psk_list


def _get_formatted_psk(psk_list):
    headers = ['PSK', 'Id', 'Secret']
    formatted_data = []

    for psk_data in psk_list:
        formatted_data.append(
            [psk_data['psk'], '\n'.join(psk_data['id']), psk_data['secret']]
        )

    return tabulate(formatted_data, headers=headers)


def show_psk(raw: bool):
    config = ConfigTreeQuery()
    if not config.exists('vpn ipsec authentication psk'):
        raise vyos.opmode.UnconfiguredSubsystem(
            'VPN ipsec psk authentication is not configured'
        )

    psk = _get_raw_psk()
    if raw:
        return psk
    return _get_formatted_psk(psk)


# PSK block end


def _get_sitetosite_peer_config(peer: str):
    """
    Return site-to-site peers configuration
    :return: site-to-site peers configuration
    :rtype: list
    """
    conf: ConfigTreeQuery = ConfigTreeQuery()
    config_path = ['vpn', 'ipsec', 'site-to-site', 'peer', peer]
    peers_config = conf.get_config_dict(
        config_path,
        key_mangling=('-', '_'),
        get_first_key=True,
        no_tag_node_value_mangle=True,
        with_recursive_defaults=True,
    )
    return peers_config


if __name__ == '__main__':
    try:
        res = vyos.opmode.run(sys.modules[__name__])
        if res:
            print(res)
    except (ValueError, vyos.opmode.Error) as e:
        print(e)
        sys.exit(1)
