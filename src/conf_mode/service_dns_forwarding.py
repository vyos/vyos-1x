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
import subprocess

from sys import exit
from glob import glob

from vyos import dns_filtering
from vyos.config import Config
from vyos.configdiff import get_config_diff
from vyos.hostsd_client import Client as hostsd_client
from vyos.hostsd_client import VyOSHostsdError
from vyos.template import render
from vyos.template import bracketize_ipv6
from vyos.utils.boot import boot_configuration_complete
from vyos.utils.network import interface_exists
from vyos.utils.permission import chown
from vyos import ConfigError
from vyos import airbag
airbag.enable()

pdns_rec_user_group = 'pdns'
pdns_rec_run_dir = '/run/pdns-recursor'
pdns_rec_lua_conf_file = f'{pdns_rec_run_dir}/recursor.conf.lua'
pdns_rec_hostsd_lua_conf_file = f'{pdns_rec_run_dir}/recursor.vyos-hostsd.conf.lua'
pdns_rec_hostsd_zones_file = f'{pdns_rec_run_dir}/recursor.forward-zones.conf'
pdns_rec_config_file = f'{pdns_rec_run_dir}/recursor.conf'
pdns_rec_systemd_override = '/run/systemd/system/pdns-recursor.service.d/override.conf'

hostsd_tag = 'static'

def get_config(config=None):
    if config:
        conf = config
    else:
        conf = Config()
    base = ['service', 'dns', 'forwarding']
    if not conf.exists(base):
        return None

    dns = conf.get_config_dict(base, key_mangling=('-', '_'),
                               no_tag_node_value_mangle=True,
                               get_first_key=True,
                               with_recursive_defaults=True)

    filtering = dns.get('filtering', {})
    if isinstance(filtering, dict) and isinstance(filtering.get('list'), dict):
        for name, settings in filtering['list'].items():
            settings['_max_size_explicit'] = conf.exists(
                base + ['filtering', 'list', name, 'max-size'])

    dns['config_file'] = pdns_rec_config_file
    dns['config_dir'] = os.path.dirname(pdns_rec_config_file)
    try:
        dns['filtering_config'] = dns_filtering.normalize_filtering(dns.get('filtering', {}))
    except dns_filtering.FilteringError as error:
        raise ConfigError(str(error)) from error

    diff = get_config_diff(conf)
    changed_children = set(diff.node_changed_children(base))
    # _apply_resolver also reads system name-server (DHCP interface tags), so
    # the filtering-only shortcut must not hide a change there.
    dns['filtering_only'] = (
        changed_children == {'filtering'}
        and not diff.is_node_changed(['system', 'name-server'])
    )

    # some additions to the default dictionary
    if 'system' in dns:
        base_nameservers = ['system', 'name-server']
        if conf.exists(base_nameservers):
            dns.update({'system_name_server': conf.return_values(base_nameservers)})

    if 'authoritative_domain' in dns:
        dns['authoritative_zones'] = []
        dns['authoritative_zone_errors'] = []
        for node in dns['authoritative_domain']:
            zonedata = dns['authoritative_domain'][node]
            if ('disable' in zonedata) or (not 'records' in zonedata):
                continue
            zone = {
                'name': node,
                'file': "{}/zone.{}.conf".format(pdns_rec_run_dir, node),
                'records': [],
            }

            recorddata = zonedata['records']

            for rtype in [ 'a', 'aaaa', 'cname', 'mx', 'ns', 'ptr', 'txt', 'spf', 'srv', 'naptr' ]:
                if rtype not in recorddata:
                    continue
                for subnode in recorddata[rtype]:
                    if 'disable' in recorddata[rtype][subnode]:
                        continue

                    rdata = recorddata[rtype][subnode]

                    if rtype in [ 'a', 'aaaa' ]:
                        if not 'address' in rdata:
                            dns['authoritative_zone_errors'].append(f'{subnode}.{node}: at least one address is required')
                            continue

                        if subnode == 'any':
                            subnode = '*'

                        for address in rdata['address']:
                            zone['records'].append({
                                'name': subnode,
                                'type': rtype.upper(),
                                'ttl': rdata['ttl'],
                                'value': address
                            })
                    elif rtype in ['cname', 'ptr']:
                        if not 'target' in rdata:
                            dns['authoritative_zone_errors'].append(f'{subnode}.{node}: target is required')
                            continue

                        zone['records'].append({
                            'name': subnode,
                            'type': rtype.upper(),
                            'ttl': rdata['ttl'],
                            'value': '{}.'.format(rdata['target'])
                        })
                    elif rtype == 'ns':
                        if not 'target' in rdata:
                            dns['authoritative_zone_errors'].append(f'{subnode}.{node}: at least one target is required')
                            continue

                        for target in rdata['target']:
                            zone['records'].append({
                                'name': subnode,
                                'type': rtype.upper(),
                                'ttl': rdata['ttl'],
                                'value': f'{target}.'
                            })

                    elif rtype == 'mx':
                        if not 'server' in rdata:
                            dns['authoritative_zone_errors'].append(f'{subnode}.{node}: at least one server is required')
                            continue

                        for servername in rdata['server']:
                            serverdata = rdata['server'][servername]
                            zone['records'].append({
                                'name': subnode,
                                'type': rtype.upper(),
                                'ttl': rdata['ttl'],
                                'value': '{} {}.'.format(serverdata['priority'], servername)
                            })
                    elif rtype == 'txt':
                        if not 'value' in rdata:
                            dns['authoritative_zone_errors'].append(f'{subnode}.{node}: at least one value is required')
                            continue

                        for value in rdata['value']:
                            zone['records'].append({
                                'name': subnode,
                                'type': rtype.upper(),
                                'ttl': rdata['ttl'],
                                'value': "\"{}\"".format(value.replace("\"", "\\\""))
                            })
                    elif rtype == 'spf':
                        if not 'value' in rdata:
                            dns['authoritative_zone_errors'].append(f'{subnode}.{node}: value is required')
                            continue

                        zone['records'].append({
                            'name': subnode,
                            'type': rtype.upper(),
                            'ttl': rdata['ttl'],
                            'value': '"{}"'.format(rdata['value'].replace("\"", "\\\""))
                        })
                    elif rtype == 'srv':
                        if not 'entry' in rdata:
                            dns['authoritative_zone_errors'].append(f'{subnode}.{node}: at least one entry is required')
                            continue

                        for entryno in rdata['entry']:
                            entrydata = rdata['entry'][entryno]
                            if not 'hostname' in entrydata:
                                dns['authoritative_zone_errors'].append(f'{subnode}.{node}: hostname is required for entry {entryno}')
                                continue

                            if not 'port' in entrydata:
                                dns['authoritative_zone_errors'].append(f'{subnode}.{node}: port is required for entry {entryno}')
                                continue

                            zone['records'].append({
                                'name': subnode,
                                'type': rtype.upper(),
                                'ttl': rdata['ttl'],
                                'value': '{} {} {} {}.'.format(entrydata['priority'], entrydata['weight'], entrydata['port'], entrydata['hostname'])
                            })
                    elif rtype == 'naptr':
                        if not 'rule' in rdata:
                            dns['authoritative_zone_errors'].append(f'{subnode}.{node}: at least one rule is required')
                            continue

                        for ruleno in rdata['rule']:
                            ruledata = rdata['rule'][ruleno]
                            flags = ""
                            if 'lookup-srv' in ruledata:
                                flags += "S"
                            if 'lookup-a' in ruledata:
                                flags += "A"
                            if 'resolve-uri' in ruledata:
                                flags += "U"
                            if 'protocol-specific' in ruledata:
                                flags += "P"

                            if 'order' in ruledata:
                                order = ruledata['order']
                            else:
                                order = ruleno

                            if 'regexp' in ruledata:
                                regexp= ruledata['regexp'].replace("\"", "\\\"")
                            else:
                                regexp = ''

                            if ruledata['replacement']:
                                replacement = '{}.'.format(ruledata['replacement'])
                            else:
                                replacement = ''

                            zone['records'].append({
                                'name': subnode,
                                'type': rtype.upper(),
                                'ttl': rdata['ttl'],
                                'value': '{} {} "{}" "{}" "{}" {}'.format(order, ruledata['preference'], flags, ruledata['service'], regexp, replacement)
                            })

            dns['authoritative_zones'].append(zone)

    if 'zone_cache' in dns:
        # convert refresh interval to sec:
        for _, zone_conf in dns['zone_cache'].items():
            if 'options' in zone_conf \
                    and 'refresh' in zone_conf['options']:

                if 'on_reload' in zone_conf['options']['refresh']:
                    interval = 0
                else:
                    interval = zone_conf['options']['refresh']['interval']
                zone_conf['options']['refresh']['interval'] = interval

    return dns

def verify(dns):
    # bail out early - looks like removal from running config
    if not dns:
        return None

    if 'listen_address' not in dns:
        raise ConfigError('DNS forwarding requires a listen-address')

    if 'allow_from' not in dns:
        raise ConfigError('DNS forwarding requires an allow-from network')

    # we cannot use dict_search() when testing for domain servers
    # as a domain will contains dot's which is out dictionary delimiter.
    if 'domain' in dns:
        for domain in dns['domain']:
            if 'name_server' not in dns['domain'][domain]:
                raise ConfigError(f'No server configured for domain {domain}!')

    if 'dns64_prefix' in dns:
        dns_prefix = dns['dns64_prefix'].split('/')[1]
        # RFC 6147 requires prefix /96
        if int(dns_prefix) != 96:
            raise ConfigError('DNS 6to4 prefix must be of length /96')

    if ('authoritative_zone_errors' in dns) and dns['authoritative_zone_errors']:
        for error in dns['authoritative_zone_errors']:
            print(error)
        raise ConfigError('Invalid authoritative records have been defined')

    if 'system' in dns:
        if not 'system_name_server' in dns:
            print('Warning: No "system name-server" configured')

    if 'zone_cache' in dns:
        for name, conf in dns['zone_cache'].items():
            if ('source' not in conf) \
                    or ('url' in conf['source'] and 'axfr' in conf['source']):
                raise ConfigError(f'Invalid configuration for zone "{name}": '
                                  f'Please select one source type "url" or "axfr".')

    return None


def generate(dns):
    # Publish files under apply's barrier, not between configd's two calls.
    return None


def _generate_config(dns):
    if not dns or dns['filtering_only']:
        return None

    dns_filtering.ensure_include()
    render(pdns_rec_systemd_override, 'dns-forwarding/override.conf.j2', dns)

    render(pdns_rec_config_file, 'dns-forwarding/recursor.conf.j2', dns,
           user=pdns_rec_user_group, group=pdns_rec_user_group)

    render(pdns_rec_lua_conf_file, 'dns-forwarding/recursor.conf.lua.j2', dns,
           user=pdns_rec_user_group, group=pdns_rec_user_group)

    for zone_filename in glob(f'{pdns_rec_run_dir}/zone.*.conf'):
        os.unlink(zone_filename)

    if 'authoritative_zones' in dns:
        for zone in dns['authoritative_zones']:
            render(zone['file'], 'dns-forwarding/recursor.zone.conf.j2',
                    zone, user=pdns_rec_user_group, group=pdns_rec_user_group)


    # if vyos-hostsd didn't create its files yet, create them (empty)
    for file in [pdns_rec_hostsd_lua_conf_file, pdns_rec_hostsd_zones_file]:
        with open(file, 'a'):
            pass
        chown(file, user=pdns_rec_user_group, group=pdns_rec_user_group)

    return None

def _systemctl(*args, timeout=30, optional=False):
    try:
        subprocess.run(['systemctl', *args], check=True, timeout=timeout)
        return True
    except (OSError, subprocess.SubprocessError) as error:
        message = f'DNS forwarding: systemctl {" ".join(args)} did not complete successfully'
        if not optional:
            raise ConfigError(message) from error
        print(f'Warning: {message}')
        return False


def _apply_filtering(filtering, verify_loaded=False):
    try:
        dns_filtering.reconcile(
            filtering,
            configure=True,
            reload_config=not verify_loaded,
            verify_loaded=verify_loaded,
        )
    except (OSError, dns_filtering.FilteringError) as error:
        if any(filtering.values()) and not boot_configuration_complete():
            print(f'Warning: DNS filtering verification deferred during boot: {error}')
            dns_filtering.defer_boot_verification(filtering)
        else:
            raise ConfigError(str(error)) from error


def _apply(dns):
    systemd_service = 'pdns-recursor.service'
    invalid_desired = False
    hostsd_reload = None
    try:
        previous = dns_filtering._read_desired()
    except dns_filtering.FilteringError as error:
        print(f'Warning: DNS filtering state is unreadable; repairing it from configuration: {error}')
        previous = None
        invalid_desired = True

    if not dns:
        # DNS forwarding is removed in the commit
        _systemctl('stop', systemd_service)
        if previous is not None or invalid_desired:
            dns_filtering.reconcile(dns_filtering.normalize_filtering({}),
                                    reload_config=False, configure=True)

        if os.path.isfile(pdns_rec_config_file):
            os.unlink(pdns_rec_config_file)

        for zone_filename in glob(f'{pdns_rec_run_dir}/zone.*.conf'):
            os.unlink(zone_filename)
        return

    filtering = dns['filtering_config']
    if dns['filtering_only']:
        _apply_filtering(filtering)
    else:
        _systemctl('daemon-reload')
        hostsd_reload = _apply_resolver(dns)
        manage_filtering = any(filtering.values()) or previous is not None or invalid_desired
        with dns_filtering.recursor_reload_lock(timeout=30):
            starting = not dns_filtering.resolver_is_running()
            if starting and manage_filtering:
                with dns_filtering.boot_policy(filtering):
                    _systemctl('reload-or-restart', systemd_service, timeout=120)
            else:
                _systemctl('reload-or-restart', systemd_service, timeout=120)
        if manage_filtering:
            try:
                _apply_filtering(filtering, verify_loaded=starting or filtering == previous)
            except (ConfigError, OSError) as error:
                if starting:
                    _restore_startup_policy(error)
                raise
        if hostsd_reload is not None:
            client, reloads, reload_instance = hostsd_reload
            client.acknowledge_recursor_reload(reloads, reload_instance)


def _restore_startup_policy(error):
    # Recursor started with the staged include; put the journaled policy back.
    try:
        dns_filtering.restore_journaled_policy()
    except (OSError, ValueError, dns_filtering.FilteringError) as restore_error:
        raise ConfigError(f'{error}; previous DNS filtering policy could not be '
                          f'restored: {restore_error}') from restore_error


def _apply_resolver(dns):
    hc = hostsd_client()
    hc.delete_name_servers([hostsd_tag])
    if 'name_server' in dns:
        nameservers = [
            f"{bracketize_ipv6(host)}:{settings['port']}"
            for host, settings in dns['name_server'].items()
        ]
        hc.add_name_servers({hostsd_tag: nameservers})

    # Tag order determines nameserver precedence.
    hc.delete_name_server_tags_recursor(hc.get_name_server_tags_recursor())
    hc.add_name_server_tags_recursor([hostsd_tag])
    if 'system' in dns:
        hc.add_name_server_tags_recursor(['system'])
    else:
        hc.delete_name_server_tags_recursor(['system'])

    # system_name_server may contain either addresses or DHCP interfaces.
    for key in ('system_name_server', 'dhcp'):
        for interface in dns.get(key, []):
            if interface_exists(interface):
                hc.add_name_server_tags_recursor([
                    f'dhcp-{interface}', f'dhcpv6-{interface}',
                ])

    hc.delete_forward_zones(list(hc.get_forward_zones()))
    if 'domain' in dns:
        zones = {
            domain: {
                **settings,
                'name_server': [
                    f"{bracketize_ipv6(host)}:{server['port']}"
                    for host, server in settings['name_server'].items()
                ],
            }
            for domain, settings in dns['domain'].items()
        }
        hc.add_forward_zones(zones)

    hc.delete_authoritative_zones(list(hc.get_authoritative_zones()))
    if 'authoritative_zones' in dns:
        hc.add_authoritative_zones([
            zone['name'] for zone in dns['authoritative_zones']
        ])
    result = hc.apply(defer_recursor_reload=True)
    return hc, result.get('pending_reloads', {}), result.get('reload_instance')


def _schedule_filtering_timer(dns):
    if dns and any(dns['filtering_config'].values()):
        _systemctl('start', 'vyos-dns-filtering.timer', optional=True)
    else:
        _systemctl('stop', 'vyos-dns-filtering.timer', optional=True)


def apply(dns):
    try:
        with dns_filtering.apply_barrier():
            if dns and dns['filtering_only'] and not dns_filtering.resolver_is_running():
                dns['filtering_only'] = False
            _generate_config(dns)
            _apply(dns)
            _schedule_filtering_timer(dns)
    except (OSError, VyOSHostsdError, dns_filtering.FilteringError) as error:
        raise ConfigError(str(error)) from error
    if dns and any(dns['filtering_config'].values()):
        _systemctl('start', '--no-block', 'vyos-dns-filtering.service', optional=True)


if __name__ == '__main__':
    try:
        c = get_config()
        verify(c)
        generate(c)
        apply(c)
    except ConfigError as e:
        print(e)
        exit(1)
