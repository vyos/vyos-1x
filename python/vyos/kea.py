# Copyright VyOS maintainers and contributors <maintainers@vyos.io>
#
# This library is free software; you can redistribute it and/or
# modify it under the terms of the GNU Lesser General Public
# License as published by the Free Software Foundation; either
# version 2.1 of the License, or (at your option) any later version.
#
# This library is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
# Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public
# License along with this library.  If not, see <http://www.gnu.org/licenses/>.

import json
import math
import os
import re
import socket

from datetime import datetime
from datetime import timezone

from vyos import ConfigError
from vyos.template import is_ipv6
from vyos.template import netmask_from_cidr
from vyos.utils.dict import dict_search_args
from vyos.utils.file import file_permissions
from vyos.utils.file import makedir
from vyos.utils.process import run, rc_cmd

kea4_options = {
    'name_server': 'domain-name-servers',
    'domain_name': 'domain-name',
    'domain_search': 'domain-search',
    'ntp_server': 'ntp-servers',
    'pop_server': 'pop-server',
    'smtp_server': 'smtp-server',
    'time_server': 'time-servers',
    'wins_server': 'netbios-name-servers',
    'default_router': 'routers',
    'server_identifier': 'dhcp-server-identifier',
    'tftp_server_name': 'tftp-server-name',
    'bootfile_size': 'boot-size',
    'time_offset': 'time-offset',
    'wpad_url': 'wpad-url',
    'ipv6_only_preferred': 'v6-only-preferred',
    'captive_portal': 'v4-captive-portal',
    'capwap_controller': 'capwap-ac-v4',
    'interface_mtu': 'interface-mtu',
    'bootfile_name': 'boot-file-name',
}

kea6_options = {
    'info_refresh_time': 'information-refresh-time',
    'name_server': 'dns-servers',
    'domain_search': 'domain-search',
    'nis_domain': 'nis-domain-name',
    'nis_server': 'nis-servers',
    'nisplus_domain': 'nisp-domain-name',
    'nisplus_server': 'nisp-servers',
    'sntp_server': 'sntp-servers',
    'captive_portal': 'v6-captive-portal',
    'capwap_controller': 'capwap-ac-v6',
}

kea_ctrl_socket = '/var/run/kea/dhcp{inet}{vrf_append}-ctrl-socket'
kea4_vendor_option_space = 'vendor-encapsulated-options-space'


def _format_hex_string(in_str):
    out_str = ''
    # if input is divisible by 2, add : every 2 chars
    if len(in_str) > 0 and len(in_str) % 2 == 0:
        out_str = ':'.join(a + b for a, b in zip(in_str[::2], in_str[1::2]))
    else:
        out_str = in_str

    return out_str


def _find_list_of_dict_index(lst, key='ip', value=''):
    """
    Find the index entry of list of dict matching the dict value
    Example:
        % lst = [{'ip': '192.0.2.1'}, {'ip': '192.0.2.2'}]
        % _find_list_of_dict_index(lst, key='ip', value='192.0.2.2')
        % 1
    """
    idx = next((index for (index, d) in enumerate(lst) if d[key] == value), None)
    return idx


def _read_posix_timezone(tz_name):
    try:
        with open(f'/usr/share/zoneinfo/{tz_name}', 'rb') as f:
            return f.read().split(b'\n')[-2].decode('utf-8').replace(',', '\\,')
    except (FileNotFoundError, IOError, IndexError) as e:
        raise ConfigError(f'Failed to read timezone data for: {tz_name}') from e


def kea_fix_data_dir(path: str, user: str = '_kea', group: str = 'vyattacfg'):
    """
    Hand the persistent Kea data directory and everything below it to Kea.
    Ownership is by numeric id, which can shift between releases when system
    users are added or removed, so it has to be enforced on every commit.
    """
    from grp import getgrnam
    from pwd import getpwnam

    uid = getpwnam(user).pw_uid
    gid = getgrnam(group).gr_gid

    makedir(path, user=user, group=group)
    # setgid: files created by Kea inherit the group
    os.chmod(path, 0o2750)
    for dirpath, _, filenames in os.walk(path):
        for entry in [dirpath] + [os.path.join(dirpath, f) for f in filenames]:
            try:
                # never follow links: Kea can write here, this runs as root
                os.chown(entry, uid, gid, follow_symlinks=False)
            except FileNotFoundError:
                # Kea's lease file cleanup may remove files at any time
                pass


def kea_test_config(process: str, config_path: str) -> tuple[bool, str]:
    result, output = rc_cmd(f'{process} -t {config_path}')

    if result == 0:
        return (True, None)

    find = re.search(r'Error encountered:\s([^\n$]+)', output)
    return (False, find[1] if find else None)


def _custom_option_value(option_def, values):
    values = values if isinstance(values, list) else [values]

    if option_def['type'] == 'binary':
        return {
            'data': ''.join(
                value.replace(':', '').removeprefix('0x') for value in values
            ),
            'csv-format': False,
        }

    return {'data': ', '.join(values)}


def kea_parse_options(config, dhcp_config=None):
    options = []
    dhcp_config = dhcp_config or {}
    custom_option_defs = dhcp_config.get('custom_option', {})

    for node, option_name in kea4_options.items():
        if node not in config:
            continue

        value = (
            ', '.join(config[node]) if isinstance(config[node], list) else config[node]
        )
        options.append({'name': option_name, 'data': value})

    if 'client_prefix_length' in config:
        options.append(
            {
                'name': 'subnet-mask',
                'data': netmask_from_cidr('0.0.0.0/' + config['client_prefix_length']),
            }
        )

    if 'ip_forwarding' in config:
        options.append({'name': 'ip-forwarding', 'data': 'true'})

    if 'static_route' in config:
        default_route = ''

        if 'default_router' in config:
            default_route = f'0.0.0.0/0 - {config["default_router"]}'

        routes = [
            f'{route} - {route_options["next_hop"]}'
            for route, route_options in config['static_route'].items()
        ]

        options.append(
            {
                'name': 'classless-static-route',
                'data': ', '.join(
                    routes if not default_route else routes + [default_route]
                ),
            }
        )

    if 'time_zone' in config:
        tz_string = _read_posix_timezone(config['time_zone'])
        options.append({'name': 'pcode', 'data': tz_string})
        options.append({'name': 'tcode', 'data': config['time_zone']})

    unifi_controller = dict_search_args(
        config, 'vendor_option', 'ubiquiti', 'unifi_controller'
    )
    if unifi_controller:
        if not any(
            option['name'] == 'vendor-encapsulated-options' for option in options
        ):
            options.append({'name': 'vendor-encapsulated-options'})
        options.append(
            {
                'name': 'ubnt',
                'data': unifi_controller,
                'space': kea4_vendor_option_space,
            }
        )

    custom_options = config.get('custom_option', {})
    if custom_options:
        for name, option in custom_options.items():
            option_data = {'name': name}
            option_data.update(
                _custom_option_value(custom_option_defs[name], option['value'])
            )
            options.append(option_data)

    vendor_options = config.get('vendor_option', {})
    custom_vendor_options = {
        name: option
        for name, option in vendor_options.items()
        if name != 'ubiquiti' and 'value' in option
    }
    if custom_vendor_options:
        if not any(
            option['name'] == 'vendor-encapsulated-options' for option in options
        ):
            options.append({'name': 'vendor-encapsulated-options'})

        for name, option in custom_vendor_options.items():
            option_data = {'name': name, 'space': kea4_vendor_option_space}
            option_data.update(
                _custom_option_value(custom_option_defs[name], option['value'])
            )
            options.append(option_data)

    return options


def _iter_dhcp4_option_configs(config):
    if not isinstance(config, dict):
        return

    shared_networks = config.get('shared_network_name', config)
    if not isinstance(shared_networks, dict):
        return

    for network_config in shared_networks.values():
        if not isinstance(network_config, dict) or 'disable' in network_config:
            continue

        if 'option' in network_config:
            yield network_config['option']

        for subnet_config in network_config.get('subnet', {}).values():
            if not isinstance(subnet_config, dict) or 'disable' in subnet_config:
                continue

            if 'option' in subnet_config:
                yield subnet_config['option']

            for range_config in subnet_config.get('range', {}).values():
                if isinstance(range_config, dict) and 'option' in range_config:
                    yield range_config['option']

            for host_config in subnet_config.get('static_mapping', {}).values():
                if (
                    isinstance(host_config, dict)
                    and 'disable' not in host_config
                    and 'option' in host_config
                ):
                    yield host_config['option']


def _find_custom_option_values(config):
    for option_config in _iter_dhcp4_option_configs(config):
        custom_options = option_config.get('custom_option', {})
        if custom_options:
            for name, option in custom_options.items():
                yield name, option, False

        vendor_options = option_config.get('vendor_option', {})
        for name, option in vendor_options.items():
            if name != 'ubiquiti' and 'value' in option:
                yield name, option, True


def _find_unifi_vendor_options(config):
    for option_config in _iter_dhcp4_option_configs(config):
        unifi_controller = dict_search_args(
            option_config, 'vendor_option', 'ubiquiti', 'unifi_controller'
        )
        if unifi_controller:
            yield unifi_controller


def kea_parse_vendor_option_defs(config):
    option_defs_by_name = {}
    option_defs_by_code = {}
    custom_option_defs = config.get('custom_option', {})

    def add_option_def(option_def):
        name_key = (option_def.get('space'), option_def['name'])
        code_key = (option_def.get('space'), option_def['code'])
        if (
            name_key in option_defs_by_name
            and option_defs_by_name[name_key] != option_def
        ):
            raise ConfigError(
                f'Conflicting DHCP custom option definition: {option_def["name"]}'
            )

        if (
            code_key in option_defs_by_code
            and option_defs_by_code[code_key] != option_def
        ):
            raise ConfigError(
                f'Conflicting DHCP custom option definition: {option_def["name"]}'
            )

        option_defs_by_name[name_key] = option_def
        option_defs_by_code[code_key] = option_def

    if any(_find_unifi_vendor_options(config)):
        option_def = {
            'name': 'ubnt',
            'code': 1,
            'type': 'ipv4-address',
            'space': kea4_vendor_option_space,
        }
        add_option_def(option_def)

    for name, option, is_vendor in _find_custom_option_values(config):
        definition = custom_option_defs[name]
        option_def = {
            'name': name,
            'code': int(definition['code']),
            'type': definition['type'],
        }

        if is_vendor:
            option_def['space'] = kea4_vendor_option_space

        if 'array' in definition:
            option_def['array'] = True

        add_option_def(option_def)

    return list(option_defs_by_name.values())


def verify_kea_custom_options(config):
    custom_option_defs = config.get('custom_option', {})

    for name, option in custom_option_defs.items():
        missing_nodes = []
        for node in ['code', 'type']:
            if node not in option:
                missing_nodes.append(node.replace('_', '-'))

        if missing_nodes:
            raise ConfigError(
                f'DHCP custom option "{name}" requires {" and ".join(missing_nodes)}'
            )

        if option['type'] == 'binary' and 'array' in option:
            raise ConfigError(
                f'DHCP custom option "{name}" binary type cannot be an array'
            )

    for name, option, _ in _find_custom_option_values(config):
        if name not in custom_option_defs:
            raise ConfigError(f'DHCP custom option "{name}" is not defined')

        option_def = custom_option_defs[name]
        values = (
            option['value'] if isinstance(option['value'], list) else [option['value']]
        )
        if (
            len(values) > 1
            and 'array' not in option_def
            and option_def['type'] != 'binary'
        ):
            raise ConfigError(
                f'DHCP custom option "{name}" has multiple values but array is not enabled'
            )

        if option_def['type'] == 'binary':
            for value in values:
                hex_value = value.replace(':', '').removeprefix('0x')
                if not re.fullmatch(r'([0-9a-fA-F]{2})+', hex_value):
                    raise ConfigError(
                        f'DHCP custom option "{name}" binary data must contain '
                        'full hexadecimal octets'
                    )


def kea_parse_subnet(subnet, config, dhcp_config=None):
    dhcp_config = dhcp_config or {}
    out = {
        'subnet': subnet,
        'id': int(config['subnet_id']),
        'user-context': {'enable-ping-check': False},
    }

    if 'option' in config:
        out['option-data'] = kea_parse_options(config['option'], dhcp_config)

        if 'bootfile_name' in config['option']:
            out['boot-file-name'] = config['option']['bootfile_name']

        if 'bootfile_server' in config['option']:
            out['next-server'] = config['option']['bootfile_server']

    if 'ignore_client_id' in config:
        out['match-client-id'] = False

    if 'lease' in config:
        out['valid-lifetime'] = int(config['lease'])
        out['max-valid-lifetime'] = int(config['lease'])

    if 'ping_check' in config:
        out['user-context']['enable-ping-check'] = True

    if 'client_class' in config:
        out['client-class'] = config['client_class']

    if 'range' in config:
        pools = []
        for num, range_config in config['range'].items():
            start, stop = range_config['start'], range_config['stop']
            pool = {'pool': f'{start} - {stop}'}

            if 'option' in range_config:
                pool['option-data'] = kea_parse_options(
                    range_config['option'], dhcp_config
                )

                if 'bootfile_name' in range_config['option']:
                    pool['boot-file-name'] = range_config['option']['bootfile_name']

                if 'bootfile_server' in range_config['option']:
                    pool['next-server'] = range_config['option']['bootfile_server']

            if 'client_class' in range_config:
                pool['client-class'] = range_config['client_class']

            pools.append(pool)
        out['pools'] = pools

    if 'static_mapping' in config:
        reservations = []
        for host, host_config in config['static_mapping'].items():
            if 'disable' in host_config:
                continue

            if 'mac' not in host_config and 'duid' not in host_config:
                continue

            reservation = {
                'hostname': host,
            }

            if 'mac' in host_config:
                reservation['hw-address'] = host_config['mac']

            if 'duid' in host_config:
                reservation['duid'] = host_config['duid']

            if 'ip_address' in host_config:
                reservation['ip-address'] = host_config['ip_address']

            if 'option' in host_config:
                reservation['option-data'] = kea_parse_options(
                    host_config['option'], dhcp_config
                )

                if 'bootfile_name' in host_config['option']:
                    reservation['boot-file-name'] = host_config['option'][
                        'bootfile_name'
                    ]

                if 'bootfile_server' in host_config['option']:
                    reservation['next-server'] = host_config['option'][
                        'bootfile_server'
                    ]

            reservations.append(reservation)
        out['reservations'] = reservations

    if 'dynamic_dns_update' in config:
        out.update(kea_parse_ddns_settings(config['dynamic_dns_update']))

    return out


def kea6_parse_options(config):
    options = []

    for node, option_name in kea6_options.items():
        if node not in config:
            continue

        value = (
            ', '.join(config[node]) if isinstance(config[node], list) else config[node]
        )
        options.append({'name': option_name, 'data': value})

    if 'sip_server' in config:
        sip_servers = config['sip_server']

        addrs = []
        hosts = []

        for server in sip_servers:
            if is_ipv6(server):
                addrs.append(server)
            else:
                hosts.append(server)

        if addrs:
            options.append({'name': 'sip-server-addr', 'data': ', '.join(addrs)})

        if hosts:
            options.append({'name': 'sip-server-dns', 'data': ', '.join(hosts)})

    if 'time_zone' in config:
        tz_string = _read_posix_timezone(config['time_zone'])
        options.append({'name': 'new-posix-timezone', 'data': tz_string})
        options.append({'name': 'new-tzdb-timezone', 'data': config['time_zone']})

    cisco_tftp = dict_search_args(config, 'vendor_option', 'cisco', 'tftp-server')
    if cisco_tftp:
        options.append(
            {'name': 'tftp-servers', 'code': 2, 'space': 'cisco', 'data': cisco_tftp}
        )

    return options


def kea6_parse_subnet(subnet, config):
    out = {'subnet': subnet, 'id': int(config['subnet_id'])}

    if 'option' in config:
        out['option-data'] = kea6_parse_options(config['option'])

    if 'interface' in config:
        out['interface'] = config['interface']

    if 'range' in config:
        pools = []
        for num, range_config in config['range'].items():
            pool = {}

            if 'prefix' in range_config:
                pool['pool'] = range_config['prefix']

            if 'start' in range_config:
                start = range_config['start']
                stop = range_config['stop']
                pool['pool'] = f'{start} - {stop}'

            if 'option' in range_config:
                pool['option-data'] = kea6_parse_options(range_config['option'])

            pools.append(pool)

        out['pools'] = pools

    if 'prefix_delegation' in config:
        pd_pools = []

        if 'prefix' in config['prefix_delegation']:
            for prefix, pd_conf in config['prefix_delegation']['prefix'].items():
                pd_pool = {
                    'prefix': prefix,
                    'prefix-len': int(pd_conf['prefix_length']),
                    'delegated-len': int(pd_conf['delegated_length']),
                }

                if 'excluded_prefix' in pd_conf:
                    pd_pool['excluded-prefix'] = pd_conf['excluded_prefix']
                    pd_pool['excluded-prefix-len'] = int(
                        pd_conf['excluded_prefix_length']
                    )

                pd_pools.append(pd_pool)

        out['pd-pools'] = pd_pools

    if 'lease_time' in config:
        if 'default' in config['lease_time']:
            out['valid-lifetime'] = int(config['lease_time']['default'])
        if 'maximum' in config['lease_time']:
            out['max-valid-lifetime'] = int(config['lease_time']['maximum'])
        if 'minimum' in config['lease_time']:
            out['min-valid-lifetime'] = int(config['lease_time']['minimum'])

    if 'static_mapping' in config:
        reservations = []
        for host, host_config in config['static_mapping'].items():
            if 'disable' in host_config:
                continue

            if 'mac' not in host_config and 'duid' not in host_config:
                continue

            reservation = {'hostname': host}

            if 'mac' in host_config:
                reservation['hw-address'] = host_config['mac']

            if 'duid' in host_config:
                reservation['duid'] = host_config['duid']

            if 'ipv6_address' in host_config:
                reservation['ip-addresses'] = host_config['ipv6_address']

            if 'ipv6_prefix' in host_config:
                reservation['prefixes'] = host_config['ipv6_prefix']

            if 'option' in host_config:
                reservation['option-data'] = kea6_parse_options(host_config['option'])

            reservations.append(reservation)

        out['reservations'] = reservations

    return out


def kea_parse_tsig_algo(algo_spec):
    translate = {
        'md5': 'HMAC-MD5',
        'sha1': 'HMAC-SHA1',
        'sha224': 'HMAC-SHA224',
        'sha256': 'HMAC-SHA256',
        'sha384': 'HMAC-SHA384',
        'sha512': 'HMAC-SHA512',
    }
    if algo_spec not in translate:
        raise ConfigError(f'Unsupported TSIG algorithm: {algo_spec}')
    return translate[algo_spec]


def kea_parse_enable_disable(value):
    return True if value == 'enable' else False


def kea_parse_ddns_settings(config):
    data = {}

    if send_updates := config.get('send_updates'):
        data['ddns-send-updates'] = kea_parse_enable_disable(send_updates)

    if override_client_update := config.get('override_client_update'):
        data['ddns-override-client-update'] = kea_parse_enable_disable(
            override_client_update
        )

    if override_no_update := config.get('override_no_update'):
        data['ddns-override-no-update'] = kea_parse_enable_disable(override_no_update)

    if update_on_renew := config.get('update_on_renew'):
        data['ddns-update-on-renew'] = kea_parse_enable_disable(update_on_renew)

    if conflict_resolution := config.get('conflict_resolution'):
        data['ddns-use-conflict-resolution'] = kea_parse_enable_disable(
            conflict_resolution
        )

    if 'replace_client_name' in config:
        data['ddns-replace-client-name'] = config['replace_client_name']
    if 'generated_prefix' in config:
        data['ddns-generated-prefix'] = config['generated_prefix']
    if 'qualifying_suffix' in config:
        data['ddns-qualifying-suffix'] = config['qualifying_suffix']
    if 'ttl_percent' in config:
        data['ddns-ttl-percent'] = int(config['ttl_percent']) / 100
    if 'hostname_char_set' in config:
        data['hostname-char-set'] = config['hostname_char_set']
    if 'hostname_char_replacement' in config:
        data['hostname-char-replacement'] = config['hostname_char_replacement']

    return data


def _ctrl_socket_command(inet, vrf_name, command, args=None):
    if vrf_name:
        vrf_append = f'-{vrf_name}'
    else:
        vrf_append = ''

    path = kea_ctrl_socket.format(inet=inet, vrf_append=vrf_append)

    if not os.path.exists(path):
        return None

    if file_permissions(path) != '0775':
        run(f'sudo chmod 775 {path}')

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.connect(path)

        payload = {'command': command}
        if args:
            payload['arguments'] = args

        sock.send(bytes(json.dumps(payload), 'utf-8'))
        result = b''
        while True:
            data = sock.recv(4096)
            result += data
            if len(data) < 4096:
                break

        return json.loads(result.decode('utf-8'))


def kea_get_leases(inet, vrf_name):
    leases = _ctrl_socket_command(inet, vrf_name, f'lease{inet}-get-all')

    if not leases or 'result' not in leases or leases['result'] != 0:
        return []

    return leases['arguments']['leases']


def kea_add_lease(
    inet,
    vrf_name,
    ip_address,
    host_name=None,
    mac_address=None,
    iaid=None,
    duid=None,
    subnet_id=None,
):
    args = {'ip-address': ip_address}

    if host_name:
        args['hostname'] = host_name

    if subnet_id:
        args['subnet-id'] = subnet_id

    # IPv4 requires MAC address, IPv6 requires either MAC address or DUID
    if mac_address:
        args['hw-address'] = mac_address
    if duid:
        args['duid'] = duid

    # IPv6 requires IAID
    if inet == '6' and iaid:
        args['iaid'] = iaid

    result = _ctrl_socket_command(inet, vrf_name, f'lease{inet}-add', args)

    if result and 'result' in result:
        return result['result'] == 0

    return False


def kea_delete_lease(inet, vrf_name, ip_address):
    args = {'ip-address': ip_address}

    result = _ctrl_socket_command(inet, vrf_name, f'lease{inet}-del', args)

    if result and 'result' in result:
        return result['result'] == 0

    return False


def kea_get_active_config(inet, vrf_name):
    config = _ctrl_socket_command(inet, vrf_name, 'config-get')

    if not config or 'result' not in config or config['result'] != 0:
        return None

    return config


def kea_get_dhcp_pools(config, inet):
    shared_networks = dict_search_args(
        config, 'arguments', f'Dhcp{inet}', 'shared-networks'
    )
    return [network['name'] for network in shared_networks] if shared_networks else []


def kea_get_pool_from_subnet_id(config, inet, subnet_id):
    shared_networks = dict_search_args(
        config, 'arguments', f'Dhcp{inet}', 'shared-networks'
    )

    if not shared_networks:
        return None

    for network in shared_networks:
        if f'subnet{inet}' not in network:
            continue

        for subnet in network[f'subnet{inet}']:
            if 'id' in subnet and int(subnet['id']) == int(subnet_id):
                return network['name']

    return None


def kea_get_domain_from_subnet_id(config, inet, subnet_id):
    shared_networks = dict_search_args(
        config, 'arguments', f'Dhcp{inet}', 'shared-networks'
    )

    if not shared_networks:
        return None

    for network in shared_networks:
        if f'subnet{inet}' not in network:
            continue

        for subnet in network[f'subnet{inet}']:
            if 'id' in subnet and int(subnet['id']) == int(subnet_id):
                for option in subnet['option-data']:
                    if option['name'] == 'domain-name':
                        return option['data']

                # domain-name is not found in subnet, fallback to shared-network pool option
                for option in network['option-data']:
                    if option['name'] == 'domain-name':
                        return option['data']

    return None


def kea_get_static_mappings(config, inet, pools=[]) -> list:
    """
    Get DHCP static mapping from active Kea DHCPv4 or DHCPv6 configuration
    :return list
    """
    shared_networks = dict_search_args(
        config, 'arguments', f'Dhcp{inet}', 'shared-networks'
    )

    mappings = []

    if shared_networks:
        for network in shared_networks:
            if f'subnet{inet}' not in network:
                continue

            for p in pools:
                if network['name'] == p:
                    for subnet in network[f'subnet{inet}']:
                        if 'reservations' in subnet:
                            for reservation in subnet['reservations']:
                                mapping = {'pool': p, 'subnet': subnet['subnet']}
                                mapping.update(reservation)
                                # rename 'ip(v6)-address' to 'ip', inet6 has 'ipv6-address' and inet has 'ip-address'
                                mapping['ip'] = mapping.pop(
                                    'ipv6-address', mapping.pop('ip-address', None)
                                )
                                # rename 'hw-address' to 'mac'
                                mapping['mac'] = mapping.pop('hw-address', None)
                                mappings.append(mapping)

    return mappings


def kea_get_server_leases(
    config, inet, vrf_name, pools=[], state=[], origin=None
) -> list:
    """
    Get DHCP server leases from active Kea DHCPv4 or DHCPv6 configuration
    :return list
    """
    leases = kea_get_leases(inet, vrf_name)

    data = []
    for lease in leases:
        lifetime = lease['valid-lft']
        start = lease['cltt']
        expiry = start + lifetime

        lease['start_time'] = datetime.fromtimestamp(start, timezone.utc)
        lease['expire_time'] = (
            datetime.fromtimestamp(expiry, timezone.utc) if expiry else None
        )

        data_lease = {}
        data_lease['ip'] = lease['ip-address']
        lease_state_long = {0: 'active', 1: 'rejected', 2: 'expired'}
        data_lease['state'] = lease_state_long[lease['state']]
        data_lease['pool'] = (
            kea_get_pool_from_subnet_id(config, inet, lease['subnet-id'])
            if config
            else '-'
        )
        data_lease['domain'] = (
            kea_get_domain_from_subnet_id(config, inet, lease['subnet-id'])
            if config
            else ''
        )
        data_lease['end'] = (
            lease['expire_time'].timestamp() if lease['expire_time'] else None
        )
        data_lease['origin'] = 'local'  # TODO: Determine remote in HA
        # remove trailing dot in 'hostname' to ensure consistency for `vyos-hostsd-client`
        data_lease['hostname'] = lease.get('hostname', '').rstrip('.') or '-'
        data_lease['mac'] = lease.get('hw-address', '-')

        if inet == '4':
            data_lease['start'] = lease['start_time'].timestamp()
            # DHCPv4 option 61. Kea returns it already colon separated, so
            # unlike the DHCPv6 DUID below it must not go through
            # _format_hex_string() -- that would insert a second colon after
            # every existing one.
            #
            # `or` rather than a get() default: Lease4::toElement() omits the
            # key for a client that sent no option 61, but this way an empty
            # string reads as '-' too, matching 'hostname' two lines above.
            data_lease['client_id'] = lease.get('client-id') or '-'

        if inet == '6':
            data_lease['last_communication'] = lease['start_time'].timestamp()
            data_lease['duid'] = _format_hex_string(lease['duid'])
            data_lease['type'] = lease['type']

            if lease['type'] == 'IA_PD':
                prefix_len = lease['prefix-len']
                data_lease['ip'] += f'/{prefix_len}'

        data_lease['remaining'] = ''

        now = datetime.now(timezone.utc)
        if lease['valid-lft'] > 0 and lease['expire_time'] > now:
            # keep whole seconds, raw output should be JSON serializable;
            # round up so that unexpired leases never show zero
            data_lease['remaining'] = math.ceil(
                (lease['expire_time'] - now).total_seconds()
            )

        # Do not add old leases
        if (
            data_lease['remaining'] != ''
            and data_lease['pool'] in pools
            and data_lease['state'] != 'free'
            and (not state or state == 'all' or data_lease['state'] in state)
        ):
            data.append(data_lease)

        # deduplicate
        checked = []
        for entry in data:
            addr = entry.get('ip')
            if addr not in checked:
                checked.append(addr)
            else:
                idx = _find_list_of_dict_index(data, key='ip', value=addr)
                if idx is not None:
                    data.pop(idx)

    return data


def _kea_hex_literal(value):
    if value.startswith('0x'):
        return value
    return f'0x{value.encode().hex().lower()}'


def _build_hex_condition(kea_path, value):
    return f'{kea_path}.hex == {_kea_hex_literal(value)}'


def _build_relay_hex_condition(sub_option_index, value):
    return _build_hex_condition(f'relay4[{sub_option_index}]', value)


# characters with special meaning in Kea's (PCRE-like) match() regex syntax
_KEA_REGEX_SPECIAL = re.compile(r'([.^$*+?()\[\]{}|\\])')


def _build_contains_condition(kea_path, value):
    # match() searches case-sensitively, so both sides are lower-cased;
    # the option content is unknown at config-render time, so it has to be
    # lower-cased by the expression itself via lcase()
    pattern = _KEA_REGEX_SPECIAL.sub(r'\\\1', value.lower())
    return f"match('.*{pattern}.*', lcase({kea_path}.hex))"


def _build_option_match_condition(option_number, match_config):
    kea_path = f'option[{option_number}]'

    if 'substring' in match_config:
        return _build_contains_condition(kea_path, match_config['substring']['value'])

    return _build_hex_condition(kea_path, match_config['value'])


def kea_build_client_class_test(config):
    conditions = []

    if 'relay_agent_information' in config:
        if 'circuit_id' in config['relay_agent_information']:
            conditions.append(
                _build_relay_hex_condition(
                    1, config['relay_agent_information']['circuit_id']
                )
            )
        if 'remote_id' in config['relay_agent_information']:
            conditions.append(
                _build_relay_hex_condition(
                    2, config['relay_agent_information']['remote_id']
                )
            )

    if 'hostname' in config:
        conditions.append(_build_option_match_condition(12, config['hostname']))

    if 'vendor_class_id' in config:
        conditions.append(_build_option_match_condition(60, config['vendor_class_id']))

    test = ' and '.join(conditions)

    return test
