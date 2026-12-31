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
import re
from glob import glob
from sys import exit

from vyos.base import Warning
from vyos.config import Config
from vyos.configverify import verify_interface_exists
from vyos.configverify import dynamic_interface_pattern
from vyos.template import render
from vyos.utils.process import call
from vyos.utils.network import interface_exists
from vyos import ConfigError
from vyos import airbag

airbag.enable()

run_dir = r'/run/ddclient'
config_file = os.path.join(run_dir, 'ddclient.conf')
systemd_override = r'/run/systemd/system/ddclient.service.d/override.conf'

# Protocols that require zone
zone_necessary = [
    'cloudflare',
    'digitalocean',
    'godaddy',
    'hetzner',
    'gandi',
    'nfsn',
    'nsupdate',
]
zone_supported = zone_necessary + ['dnsexit2', 'porkbun', 'zoneedit1']

# Protocols that do not require username
username_unnecessary = [
    '1984',
    'cloudflare',
    'cloudns',
    'ddns.fm',
    'digitalocean',
    'dnsexit2',
    'duckdns',
    'freemyip',
    'gandi',
    'he.net',
    'hetzner',
    'keysystems',
    'njalla',
    'nsupdate',
    'regfishde',
]

# Protocols that support TTL
ttl_supported = [
    'cloudflare',
    'dnsexit2',
    'gandi',
    'hetzner',
    'godaddy',
    'nfsn',
    'nsupdate',
    'porkbun',
]

# Protocols that support both IPv4 and IPv6
dualstack_supported = [
    'cloudflare',
    'ddns.fm',
    'digitalocean',
    'dnsexit2',
    'domeneshop',
    'duckdns',
    'dyndns2',
    'easydns',
    'freedns',
    'gandi',
    'godaddy',
    'he.net',
    'hetzner',
    'infomaniak',
    'inwx',
    'mythicdyn',
    'njalla',
    'noip',
    'nsupdate',
    'porkbun',
    'regfishde',
]

# dyndns2 protocol in ddclient honors dual stack for selective servers
# because of the way it is implemented in ddclient
dyndns_dualstack_servers = [
    'app.luadns.com',
    'dynv6.com',
    'members.dyndns.org',
    'update.dedyn.io',
]


def nsupdate_key_file(service):
    return os.path.join(run_dir, f'{service}.key')


def get_config(config=None):
    if config:
        conf = config
    else:
        conf = Config()

    base = ['service', 'dns', 'dynamic']
    if not conf.exists(base):
        return None

    dyndns = conf.get_config_dict(
        base,
        key_mangling=('-', '_'),
        no_tag_node_value_mangle=True,
        get_first_key=True,
        with_recursive_defaults=True,
    )

    dyndns['config_file'] = config_file
    return dyndns


def verify(dyndns):
    # bail out early - looks like removal from running config
    if not dyndns or 'name' not in dyndns:
        return None

    # Dynamic DNS service provider - configuration validation
    for service, config in dyndns['name'].items():
        error_msg_req = f'is required for Dynamic DNS service "{service}"'
        error_msg_uns = f'is not supported for Dynamic DNS service "{service}"'

        for field in ['protocol', 'address', 'host_name']:
            if field not in config:
                raise ConfigError(f'"{field.replace("_", "-")}" {error_msg_req}')

        if not any(x in config['address'] for x in ['interface', 'web']):
            raise ConfigError(
                f'Either "interface" or "web" {error_msg_req} '
                f'with protocol "{config["protocol"]}"'
            )
        if all(x in config['address'] for x in ['interface', 'web']):
            raise ConfigError(
                f'Both "interface" and "web" at the same time {error_msg_uns} '
                f'with protocol "{config["protocol"]}"'
            )

        # If dyndns address is an interface, ensure that the interface exists
        # and warn if a non-active dynamic interface is used
        if 'interface' in config['address']:
            tmp = re.compile(dynamic_interface_pattern)
            # exclude check interface for dynamic interfaces
            if tmp.match(config['address']['interface']):
                if not interface_exists(config['address']['interface']):
                    Warning(
                        f'Interface "{config["address"]["interface"]}" does not exist yet and '
                        f'cannot be used for Dynamic DNS service "{service}" until it is up!'
                    )
            else:
                verify_interface_exists(dyndns, config['address']['interface'])

        if 'web' in config['address']:
            # If 'skip' is specified, 'url' is required as well
            if (
                'skip' in config['address']['web']
                and 'url' not in config['address']['web']
            ):
                raise ConfigError(
                    f'"url" along with "skip" {error_msg_req} with protocol "{config["protocol"]}"'
                )

        # RFC2136 (nsupdate) uses 'tsig-key' instead of 'password'
        if config['protocol'] != 'nsupdate' and 'password' not in config:
            raise ConfigError(f'"password" {error_msg_req}')

        # Other RFC2136 specific configuration validation
        if config['protocol'] == 'nsupdate':
            if 'password' in config:
                raise ConfigError(
                    f'"password" {error_msg_uns} with protocol "{config["protocol"]}"'
                )
            if 'server' not in config:
                raise ConfigError(
                    f'"server" {error_msg_req} with protocol "{config["protocol"]}"'
                )
            if 'tsig_key' not in config or len(config['tsig_key']) != 1:
                raise ConfigError(
                    f'Exactly one "tsig-key" {error_msg_req} with protocol '
                    f'"{config["protocol"]}"'
                )
            tsig_key_name, tsig_key_config = next(iter(config['tsig_key'].items()))
            if 'secret' not in tsig_key_config:
                raise ConfigError(
                    f'"tsig-key {tsig_key_name} secret" {error_msg_req} with '
                    f'protocol "{config["protocol"]}"'
                )

        elif 'tsig_key' in config:
            raise ConfigError(
                f'"tsig-key" {error_msg_uns} with protocol "{config["protocol"]}"'
            )

        if config['protocol'] in zone_necessary and 'zone' not in config:
            raise ConfigError(
                f'"zone" {error_msg_req} with protocol "{config["protocol"]}"'
            )

        if config['protocol'] not in zone_supported and 'zone' in config:
            raise ConfigError(
                f'"zone" {error_msg_uns} with protocol "{config["protocol"]}"'
            )

        if config['protocol'] not in username_unnecessary and 'username' not in config:
            raise ConfigError(
                f'"username" {error_msg_req} with protocol "{config["protocol"]}"'
            )

        if config['protocol'] not in ttl_supported and 'ttl' in config:
            raise ConfigError(
                f'"ttl" {error_msg_uns} with protocol "{config["protocol"]}"'
            )

        if config['ip_version'] == 'both':
            if config['protocol'] not in dualstack_supported:
                raise ConfigError(
                    f'Both IPv4 and IPv6 at the same time {error_msg_uns} '
                    f'with protocol "{config["protocol"]}"'
                )
            # dyndns2 protocol in ddclient honors dual stack only for dyn.com (dyndns.org)
            if (
                config['protocol'] == 'dyndns2'
                and 'server' in config
                and config['server'] not in dyndns_dualstack_servers
            ):
                raise ConfigError(
                    f'Both IPv4 and IPv6 at the same time {error_msg_uns} '
                    f'for "{config["server"]}" with protocol "{config["protocol"]}"'
                )

        if {'wait_time', 'expiry_time'} <= config.keys() and int(
            config['expiry_time']
        ) < int(config['wait_time']):
            raise ConfigError(
                f'"expiry-time" must be greater than "wait-time" for '
                f'Dynamic DNS service "{service}"'
            )

    return None


def generate(dyndns):
    # bail out early - looks like removal from running config
    if not dyndns or 'name' not in dyndns:
        return None

    # Adjust protocol specific keys
    active_key_files = set()
    for name in dyndns['name']:
        # nsupdate (RFC2136) uses:
        # - 'password' in ddclient.conf which is generated from 'tsig-key' in
        #   vyos conf, and is stored in an ephemeral file in /run/ddclient
        if dyndns['name'][name]['protocol'] == 'nsupdate':
            tsig_key_name, tsig_key_config = next(
                iter(dyndns['name'][name].pop('tsig_key').items())
            )
            key_file = nsupdate_key_file(name)
            render(
                key_file,
                'dns-dynamic/tsig.key.j2',
                {
                    'key_name': tsig_key_name,
                    'algorithm': tsig_key_config['algorithm'],
                    'secret': tsig_key_config['secret'],
                },
                permission=0o600,
            )
            active_key_files.add(key_file)
            dyndns['name'][name]['password'] = key_file

        # porkbun uses:
        # - 'root-domain' in ddclient.conf instead of 'zone' in vyos conf
        # - 'apikey' in ddclient.conf instead of 'username' in vyos conf
        # - 'secretapikey' in ddclient.conf instead of 'password' in vyos conf
        if dyndns['name'][name]['protocol'] == 'porkbun':
            dyndns['name'][name]['apikey'] = dyndns['name'][name].pop('username')
            dyndns['name'][name]['secretapikey'] = dyndns['name'][name].pop('password')
            if 'zone' in dyndns['name'][name]:
                dyndns['name'][name]['root_domain'] = dyndns['name'][name].pop('zone')

        # Gandi API key is deprecated, enforce using personal access token
        if dyndns['name'][name]['protocol'] == 'gandi':
            dyndns['name'][name]['use_personal_access_token'] = 'yes'

    # Remove any stale TSIG key files that are no longer necessary
    for key_file in glob(os.path.join(run_dir, '*.key')):
        if key_file not in active_key_files:
            os.unlink(key_file)

    render(config_file, 'dns-dynamic/ddclient.conf.j2', dyndns, permission=0o600)
    render(systemd_override, 'dns-dynamic/override.conf.j2', dyndns)
    return None


def apply(dyndns):
    systemd_service = 'ddclient.service'
    # Reload systemd manager configuration
    call('systemctl daemon-reload')

    # bail out early - looks like removal from running config
    if not dyndns or 'name' not in dyndns:
        call(f'systemctl stop {systemd_service}')
        if os.path.exists(config_file):
            os.unlink(config_file)
        # Remove any ephemeral TSIG key files generated for nsupdate services
        for key_file in glob(os.path.join(run_dir, '*.key')):
            os.unlink(key_file)
    else:
        call(f'systemctl reload-or-restart {systemd_service}')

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
