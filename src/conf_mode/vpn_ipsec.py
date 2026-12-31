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

import ipaddress
import os
import re
import jmespath

from sys import exit
from time import sleep
from ipaddress import ip_address
from netaddr import IPNetwork
from netaddr import IPRange

from vyos.base import DeprecationWarning
from vyos.config import Config
from vyos.config import config_dict_merge
from vyos.configdep import set_dependents
from vyos.configdep import call_dependents
from vyos.configdict import get_interface_dict
from vyos.configdict import leaf_node_changed
from vyos.configdict import is_node_changed
from vyos.configverify import verify_interface_exists
from vyos.configverify import dynamic_interface_pattern
from vyos.defaults import directories
from vyos.ifconfig import Interface
from vyos.pki import encode_public_key
from vyos.pki import load_private_key
from vyos.pki import wrap_certificate
from vyos.pki import wrap_crl
from vyos.pki import wrap_public_key
from vyos.pki import wrap_private_key
from vyos.template import ip_from_cidr
from vyos.template import is_ipv4
from vyos.template import is_ipv6
from vyos.template import render
from vyos.utils.network import is_ipv6_link_local
from vyos.utils.network import interface_exists
from vyos.utils.dict import dict_search
from vyos.utils.dict import dict_search_args
from vyos.utils.process import call
from vyos.utils.vti_updown_db import open_vti_updown_db_for_create_or_update
from vyos.utils.vti_updown_db import remove_vti_updown_db
from vyos import ConfigError
from vyos.base import Warning
from vyos import airbag
airbag.enable()

dhcp_wait_attempts = 2
dhcp_wait_sleep = 1

swanctl_dir        = '/etc/swanctl'
charon_conf        = '/etc/strongswan.d/charon.conf'
charon_dhcp_conf   = '/etc/strongswan.d/charon/dhcp.conf'
charon_radius_conf = '/etc/strongswan.d/charon/eap-radius.conf'
charon_systemd_conf = '/etc/strongswan.d/charon-systemd.conf'
charon_logging_conf = '/etc/strongswan.d/charon-logging.conf'
interface_conf     = '/etc/strongswan.d/interfaces_use.conf'
swanctl_conf       = f'{swanctl_dir}/swanctl.conf'

default_install_routes = 'yes'

vici_socket = '/var/run/charon.vici'

CERT_PATH   = f'{swanctl_dir}/x509/'
PUBKEY_PATH = f'{swanctl_dir}/pubkey/'
KEY_PATH    = f'{swanctl_dir}/private/'
CA_PATH     = f'{swanctl_dir}/x509ca/'
CRL_PATH    = f'{swanctl_dir}/x509crl/'

DHCP_HOOK_IFLIST = '/tmp/ipsec_dhcp_interfaces'


def _cleanup_default_prefixes(ipsec: dict, default_values: dict):
    """
    Remove default local/remote prefixes from tunnels
    that use 'transport' mode ESP and do not have explicit prefix definitions
    """
    site_to_site = dict_search_args(ipsec, 'site_to_site', 'peer') or {}

    for peer, peer_conf in site_to_site.items():
        tunnels = peer_conf.get('tunnel') or {}
        default_esp_group = peer_conf.get('default_esp_group')

        for tunnel, tunnel_conf in tunnels.items():
            # Determine ESP group name - prefer specific over default
            tunnel_esp_group = tunnel_conf.get('esp_group')
            esp_group_name = tunnel_esp_group or default_esp_group

            # Get default values for the tunnel
            tunnel_defaults = dict_search_args(
                default_values, 'site_to_site', 'peer', peer, 'tunnel', tunnel
            )

            # Skip if no defaults found or ESP group defined
            # Yes, this can happen because of user misconfiguration
            if tunnel_defaults is None or esp_group_name is None:
                continue

            # Fetch ESP group details
            esp_group_mode = dict_search_args(
                ipsec, 'esp_group', esp_group_name, 'mode'
            )

            # Only act if ESP group is in transport mode
            if esp_group_mode == 'transport':

                # Look for local and remote prefixes
                local_prefixes = dict_search_args(tunnel_conf, 'local', 'prefix')
                remote_prefixes = dict_search_args(tunnel_conf, 'remote', 'prefix')

                # Safely remove missing prefixes from defaults
                # if user has not defined them but they are in defaults
                if not local_prefixes:
                    prefix = dict_search_args(tunnel_defaults, 'local', 'prefix')
                    if prefix is not None:
                        del tunnel_defaults['local']['prefix']

                if not remote_prefixes:
                    prefix = dict_search_args(tunnel_defaults, 'remote', 'prefix')
                    if prefix is not None:
                        del tunnel_defaults['remote']['prefix']

def get_config(config=None):
    if config:
        conf = config
    else:
        conf = Config()
    base = ['vpn', 'ipsec']
    l2tp_base = ['vpn', 'l2tp', 'remote-access', 'ipsec-settings']

    # retrieve common dictionary keys
    ipsec = conf.get_config_dict(base, key_mangling=('-', '_'),
                                 no_tag_node_value_mangle=True,
                                 get_first_key=True,
                                 with_pki=True)

    ipsec['nhrp_exists'] = conf.exists(['protocols', 'nhrp', 'tunnel'])
    if ipsec['nhrp_exists']:
        set_dependents('nhrp', conf)

    if not conf.exists(base):
        ipsec.update({'deleted' : ''})
        return ipsec

    # We have to cleanup the default dict, as default values could
    # enable features which are not explicitly enabled on the
    # CLI. E.g. dead-peer-detection defaults should not be injected
    # unless the feature is explicitly opted in to by setting the
    # top-level node
    default_values = conf.get_config_defaults(**ipsec.kwargs, recursive=True)

    if 'ike_group' in ipsec:
        for name, ike in ipsec['ike_group'].items():
            if 'dead_peer_detection' not in ike:
                del default_values['ike_group'][name]['dead_peer_detection']

    # Clean up default prefixes for ESP transport-mode tunnels
    _cleanup_default_prefixes(ipsec, default_values)

    ipsec = config_dict_merge(default_values, ipsec)

    ipsec['dhcp_interfaces'] = set()
    ipsec['enabled_vti_interfaces'] = set()
    ipsec['persistent_vti_interfaces'] = set()
    ipsec['dhcp_no_address'] = {}
    ipsec['install_routes'] = 'no' if conf.exists(base + ["options", "disable-route-autoinstall"]) else default_install_routes
    ipsec['interface_change'] = leaf_node_changed(conf, base + ['interface'])

    # T8199: charon reads worker thread count and IKE_SA_INIT DoS thresholds
    # only at daemon startup - a reload (SIGHUP) does not apply them
    for node in [['options', 'dos-protection'], ['options', 'threads']]:
        if is_node_changed(conf, base + node):
            ipsec['restart_required'] = {}
            break

    if ipsec['nhrp_exists']:
        set_dependents('nhrp', conf)

    tmp = conf.get_config_dict(l2tp_base, key_mangling=('-', '_'),
                               no_tag_node_value_mangle=True,
                               get_first_key=True)
    if tmp:
        ipsec['l2tp'] = conf.merge_defaults(tmp, recursive=True)
        ipsec['l2tp_outside_address'] = conf.return_value(['vpn', 'l2tp', 'remote-access', 'outside-address'])
        ipsec['l2tp_ike_default'] = 'aes256-sha1-modp1024,3des-sha1-modp1024'
        ipsec['l2tp_esp_default'] = 'aes256-sha1,3des-sha1'

    # Collect the interface dicts for any referenced VTI interfaces in
    # case we need to bring the interface up
    ipsec['vti_interface_dicts'] = {}

    if 'site_to_site' in ipsec and 'peer' in ipsec['site_to_site']:
        for peer, peer_conf in ipsec['site_to_site']['peer'].items():
            if 'vti' in peer_conf:
                if 'bind' in peer_conf['vti']:
                    vti_interface = peer_conf['vti']['bind']
                    if vti_interface not in ipsec['vti_interface_dicts']:
                        _, vti = get_interface_dict(conf, ['interfaces', 'vti'], vti_interface)
                        ipsec['vti_interface_dicts'][vti_interface] = vti

    if 'remote_access' in ipsec:
        if 'connection' in ipsec['remote_access']:
            for name, ra_conf in ipsec['remote_access']['connection'].items():
                if 'bind' in ra_conf:
                    vti_interface = ra_conf['bind']
                    if vti_interface not in ipsec['vti_interface_dicts']:
                        _, vti = get_interface_dict(conf, ['interfaces', 'vti'], vti_interface)
                        ipsec['vti_interface_dicts'][vti_interface] = vti

    # T8262 renamed 'vpp settings ipsec' to 'vpp settings ipsec-acceleration'
    ipsec['vpp_ipsec_exists'] = conf.exists(['vpp', 'settings', 'ipsec-acceleration'])

    return ipsec

def get_dhcp_address(iface):
    addresses = Interface(iface).get_addr()
    if not addresses:
        return None
    for address in addresses:
        if not is_ipv6_link_local(address):
            return ip_from_cidr(address)
    return None

def verify_pki_x509(pki, x509_conf):
    if not pki or 'ca' not in pki or 'certificate' not in pki:
        raise ConfigError(f'PKI is not configured')

    cert_name = x509_conf['certificate']

    for ca_cert_name in x509_conf['ca_certificate']:
        if not dict_search_args(pki, 'ca', ca_cert_name, 'certificate'):
            raise ConfigError(f'Missing CA certificate on specified PKI CA certificate "{ca_cert_name}"')

    if not dict_search_args(pki, 'certificate', cert_name, 'certificate'):
        raise ConfigError(f'Missing certificate on specified PKI certificate "{cert_name}"')

    if not dict_search_args(pki, 'certificate', cert_name, 'private', 'key'):
        raise ConfigError(f'Missing private key on specified PKI certificate "{cert_name}"')

    return True

def verify_pki_rsa(pki, rsa_conf):
    if not pki or 'key_pair' not in pki:
        raise ConfigError(f'PKI is not configured')

    local_key = rsa_conf['local_key']
    remote_key = rsa_conf['remote_key']

    if not dict_search_args(pki, 'key_pair', local_key, 'private', 'key'):
        raise ConfigError(f'Missing private key on specified local-key "{local_key}"')

    if not dict_search_args(pki, 'key_pair', remote_key, 'public', 'key'):
        raise ConfigError(f'Missing public key on specified remote-key "{remote_key}"')

    return True

def verify(ipsec):
    if not ipsec or 'deleted' in ipsec:
        return

    # T8199: sanity check IKE_SA_INIT DoS protection thresholds
    dos = ipsec['options']['dos_protection']
    block = int(dos['block_threshold'])
    cookie_peer = int(dos['cookie_threshold_per_peer'])
    cookie_global = int(dos['cookie_threshold'])
    if cookie_peer >= block:
        Warning(
            f'DoS protection "cookie-threshold-per-peer" ({cookie_peer}) is not '
            f'lower than "block-threshold" ({block}), peers will be blocked '
            'before cookies are requested!'
        )
    if cookie_peer > cookie_global:
        Warning(
            f'DoS protection "cookie-threshold-per-peer" ({cookie_peer}) is higher '
            f'than "cookie-threshold" ({cookie_global})!'
        )

    if 'restart_required' in ipsec:
        Warning(
            'Changing IPsec "dos-protection" or "threads" options restarts the '
            'IKE daemon, all IKE/IPsec SAs will be re-established!'
        )

    # T8136 PPK support; keep a list of PPK IDs
    ppk_ids = []

    if 'authentication' in ipsec:
        if 'psk' in ipsec['authentication']:
            for psk, psk_config in ipsec['authentication']['psk'].items():
                if 'id' not in psk_config or 'secret' not in psk_config:
                    raise ConfigError(
                        f'Authentication psk "{psk}" missing "id" or "secret"'
                    )
        # T8136 PPK Support; Check that PPK has an ID and secret defined, and ID is unique
        if 'ppk' in ipsec['authentication']:
            for ppk, ppk_config in ipsec['authentication']['ppk'].items():
                if 'id' not in ppk_config:
                    raise ConfigError(f'Authentication PPK "{ppk}" missing "id"')
                if 'secret' not in ppk_config:
                    raise ConfigError(f'Authentication PPK "{ppk}" missing "secret"')
                for ppk_id in ppk_config['id']:
                    if ppk_id in ppk_ids:
                        raise ConfigError(
                            f'Authentication PPK "{ppk}" has duplicate ID "{ppk_id}" from another PPK. IDs should be unique.'
                        )
                    ppk_ids.append(ppk_id)

    if 'interface' in ipsec:
        tmp = re.compile(dynamic_interface_pattern)
        for interface in ipsec['interface']:
            # exclude check interface for dynamic interfaces
            if tmp.match(interface):
                verify_interface_exists(ipsec, interface, warning_only=True)
            else:
                verify_interface_exists(ipsec, interface)

    # need to use a pseudo-random function (PRF) with an authenticated encryption algorithm.
    # If a hash algorithm is defined then it will be mapped to an equivalent PRF
    if 'ike_group' in ipsec:
        # T9320: IKEv1 is deprecated and will be removed in a future StrongSwan
        # release. Collect the IKE groups actually bound to a connection so we
        # can also warn about groups without an explicit key-exchange: those
        # propose IKEv2 when initiating but still accept IKEv1 when acting as a
        # responder.
        used_ike_groups = set()

        l2tp_ike_group = dict_search('l2tp.ike_group', ipsec)
        if l2tp_ike_group:
            used_ike_groups.add(l2tp_ike_group)

        for profile_conf in (ipsec.get('profile') or {}).values():
            if 'ike_group' in profile_conf:
                used_ike_groups.add(profile_conf['ike_group'])

        for ra_conf in (dict_search('remote_access.connection', ipsec) or {}).values():
            if 'ike_group' in ra_conf:
                used_ike_groups.add(ra_conf['ike_group'])

        for peer_conf in (dict_search('site_to_site.peer', ipsec) or {}).values():
            if 'ike_group' in peer_conf:
                used_ike_groups.add(peer_conf['ike_group'])

        for ike_name, ike_config in ipsec['ike_group'].items():
            # T9320: warn about the upcoming IKEv1 removal in StrongSwan.
            key_exchange = ike_config.get('key_exchange')
            if key_exchange == 'ikev1':
                # Explicit IKEv1: the connection will stop working once
                # StrongSwan removes IKEv1 support.
                DeprecationWarning(
                    f'IKE group "{ike_name}" uses deprecated IKEv1, which will be '
                    'removed in the future. Please migrate this configuration to IKEv2.'
                )
            elif key_exchange is None and ike_name in used_ike_groups:
                # T9320: without an explicit key-exchange the group still
                # accepts incoming IKEv1 connections when acting as a responder.
                DeprecationWarning(
                    f'IKE group "{ike_name}" has no key-exchange set and will still '
                    'accept incoming deprecated IKEv1 connections. IKEv1 will be '
                    'removed in the future; please set key-exchange to IKEv2.'
                )
            for proposal, proposal_config in ike_config.get('proposal', {}).items():
                if 'encryption' in proposal_config and 'prf' not in proposal_config:
                    # list of hash algorithms that cannot be mapped to an equivalent PRF
                    algs = ['aes128gmac', 'aes192gmac', 'aes256gmac', 'sha256_96']
                    if 'hash' in proposal_config and proposal_config['hash'] in algs:
                        raise ConfigError(
                            f"A PRF algorithm is mandatory in IKE proposal {proposal}"
                        )

    if 'l2tp' in ipsec:
        if 'esp_group' in ipsec['l2tp']:
            if 'esp_group' not in ipsec or ipsec['l2tp']['esp_group'] not in ipsec['esp_group']:
                raise ConfigError(f"Invalid esp-group on L2TP remote-access config")

        if 'ike_group' in ipsec['l2tp']:
            if 'ike_group' not in ipsec or ipsec['l2tp']['ike_group'] not in ipsec['ike_group']:
                raise ConfigError(f"Invalid ike-group on L2TP remote-access config")

        if 'authentication' not in ipsec['l2tp']:
            raise ConfigError(f'Missing authentication settings on L2TP remote-access config')

        if 'mode' not in ipsec['l2tp']['authentication']:
            raise ConfigError(f'Missing authentication mode on L2TP remote-access config')

        if not ipsec['l2tp_outside_address']:
            raise ConfigError(f'Missing outside-address on L2TP remote-access config')

        if ipsec['l2tp']['authentication']['mode'] == 'pre-shared-secret':
            if 'pre_shared_secret' not in ipsec['l2tp']['authentication']:
                raise ConfigError(f'Missing pre shared secret on L2TP remote-access config')

        if ipsec['l2tp']['authentication']['mode'] == 'x509':
            if 'x509' not in ipsec['l2tp']['authentication']:
                raise ConfigError(f'Missing x509 settings on L2TP remote-access config')

            x509 = ipsec['l2tp']['authentication']['x509']

            if 'ca_certificate' not in x509 or 'certificate' not in x509:
                raise ConfigError(f'Missing x509 certificates on L2TP remote-access config')

            verify_pki_x509(ipsec['pki'], x509)

    if 'profile' in ipsec:
        for profile, profile_conf in ipsec['profile'].items():
            if 'esp_group' in profile_conf:
                if 'esp_group' not in ipsec or profile_conf['esp_group'] not in ipsec['esp_group']:
                    raise ConfigError(f"Invalid esp-group on {profile} profile")
            else:
                raise ConfigError(f"Missing esp-group on {profile} profile")

            if 'ike_group' in profile_conf:
                if 'ike_group' not in ipsec or profile_conf['ike_group'] not in ipsec['ike_group']:
                    raise ConfigError(f"Invalid ike-group on {profile} profile")
            else:
                raise ConfigError(f"Missing ike-group on {profile} profile")

            if 'authentication' not in profile_conf:
                raise ConfigError(f"Missing authentication on {profile} profile")

    if 'remote_access' in ipsec:
        if 'connection' in ipsec['remote_access']:
            for name, ra_conf in ipsec['remote_access']['connection'].items():
                if 'local_address' not in ra_conf and 'dhcp_interface' not in ra_conf:
                    raise ConfigError(f"Missing local-address or dhcp-interface on remote-access connection {name}")

                if 'dhcp_interface' in ra_conf:
                    dhcp_interface = ra_conf['dhcp_interface']

                    verify_interface_exists(ipsec, dhcp_interface)
                    dhcp_base = directories['isc_dhclient_dir']

                    if not os.path.exists(f'{dhcp_base}/dhclient_{dhcp_interface}.conf'):
                        raise ConfigError(f"Invalid dhcp-interface on remote-access connection {name}")

                    if 'disable' not in ra_conf:
                        ipsec['dhcp_interfaces'].add(dhcp_interface)

                    address = get_dhcp_address(dhcp_interface)
                    count = 0
                    while not address and count < dhcp_wait_attempts:
                        address = get_dhcp_address(dhcp_interface)
                        count += 1
                        sleep(dhcp_wait_sleep)

                    if not address:
                        ipsec['dhcp_no_address'][f'ra_{name}'] = dhcp_interface
                        print(f"Failed to get address from dhcp-interface on remote-access connection {name} -- skipped")
                        continue

                if 'esp_group' in ra_conf:
                    if 'esp_group' not in ipsec or ra_conf['esp_group'] not in ipsec['esp_group']:
                        raise ConfigError(f"Invalid esp-group on {name} remote-access config")
                else:
                    raise ConfigError(f"Missing esp-group on {name} remote-access config")

                if 'ike_group' in ra_conf:
                    if 'ike_group' not in ipsec or ra_conf['ike_group'] not in ipsec['ike_group']:
                        raise ConfigError(f"Invalid ike-group on {name} remote-access config")

                    ike = ra_conf['ike_group']
                    if dict_search(f'ike_group.{ike}.key_exchange', ipsec) != 'ikev2':
                        raise ConfigError('IPsec remote-access connections requires IKEv2!')

                else:
                    raise ConfigError(f"Missing ike-group on {name} remote-access config")

                if 'authentication' not in ra_conf:
                    raise ConfigError(f"Missing authentication on {name} remote-access config")

                if ra_conf['authentication']['server_mode'] == 'x509':
                    if 'x509' not in ra_conf['authentication']:
                        raise ConfigError(f"Missing x509 settings on {name} remote-access config")

                    x509 = ra_conf['authentication']['x509']

                    if 'ca_certificate' not in x509 or 'certificate' not in x509:
                        raise ConfigError(f"Missing x509 certificates on {name} remote-access config")

                    verify_pki_x509(ipsec['pki'], x509)
                elif ra_conf['authentication']['server_mode'] == 'pre-shared-secret':
                    if 'pre_shared_secret' not in ra_conf['authentication']:
                        raise ConfigError(f"Missing pre-shared-key on {name} remote-access config")

                if 'client_mode' not in ra_conf['authentication']:
                    raise ConfigError('Client authentication method is required!')

                if dict_search('authentication.client_mode', ra_conf) == 'eap-radius':
                    if dict_search('remote_access.radius.server', ipsec) == None:
                        raise ConfigError('RADIUS authentication requires at least one server')

                if 'bind' in ra_conf:
                    vti_interface = ra_conf['bind']
                    if not interface_exists(vti_interface):
                        raise ConfigError(f'VTI interface {vti_interface} for remote-access connection {name} does not exist!')

                    if 'disable' not in ra_conf:
                        ipsec['enabled_vti_interfaces'].add(vti_interface)
                        # remote access VPN interfaces are always up regardless of whether clients are connected
                        ipsec['persistent_vti_interfaces'].add(vti_interface)

                if 'pool' in ra_conf:
                    if {'dhcp', 'radius'} <= set(ra_conf['pool']):
                        raise ConfigError(f'Cannot use both DHCP and RADIUS for address allocation '\
                                          f'at the same time for "{name}"!')

                    if 'dhcp' in ra_conf['pool'] and len(ra_conf['pool']) > 1:
                        raise ConfigError(f'Cannot use DHCP and a predefined address pool for "{name}"!')

                    if 'radius' in ra_conf['pool'] and len(ra_conf['pool']) > 1:
                        raise ConfigError(f'Cannot use RADIUS and a predefined address pool for "{name}"!')

                    for pool in ra_conf['pool']:
                        if pool == 'dhcp':
                            if dict_search('remote_access.dhcp.server', ipsec) == None:
                                raise ConfigError('IPsec DHCP server is not configured!')
                        elif pool == 'radius':
                            if dict_search('remote_access.radius.server', ipsec) == None:
                                raise ConfigError('IPsec RADIUS server is not configured!')

                            if dict_search('authentication.client_mode', ra_conf) != 'eap-radius':
                                raise ConfigError('RADIUS IP pool requires eap-radius client authentication!')

                        elif 'pool' not in ipsec['remote_access'] or pool not in ipsec['remote_access']['pool']:
                            raise ConfigError(f'Requested pool "{pool}" does not exist!')

                # T8136 IPSEC PPK Support
                # PPKs and Childless only works with IKEv2. Check that ike-group is v2 if either option is enabled. Check that PPK ID was actually defined in authentication. Recommend use of childless when using PPKs if not already configured.
                if 'ppk' in ra_conf['authentication']:
                    ike = ra_conf['ike_group']
                    if dict_search(f'ike_group.{ike}.key_exchange', ipsec) != 'ikev2':
                        raise ConfigError(
                            f'Incorrect configuration in IKE group "{ike}": post-quantum pre-shared keys require explicit IKEv2 usage.'
                        )
                    if 'childless' not in ra_conf:
                        Warning(
                            'It is recommended to use childless IKE SAs when using PPKs'
                        )
                if 'childless' in ra_conf:
                    ike = ra_conf['ike_group']
                    if dict_search(f'ike_group.{ike}.key_exchange', ipsec) != 'ikev2':
                        raise ConfigError(
                            f'Incorrect configuration in IKE group "{ike}": childless IKE SAs can only be used with IKEv2.'
                        )

        if 'pool' in ipsec['remote_access']:
            pool_networks = []
            for pool, pool_config in ipsec['remote_access']['pool'].items():
                if 'prefix' not in pool_config and 'range' not in pool_config:
                    raise ConfigError(f'Mandatory prefix or range must be specified for pool "{pool}"!')

                if 'prefix' in pool_config and 'range' in pool_config:
                    raise ConfigError(f'Only one of prefix or range can be specified for pool "{pool}"!')

                if 'prefix' in pool_config:
                    range_is_ipv4 = is_ipv4(pool_config['prefix'])
                    range_is_ipv6 = is_ipv6(pool_config['prefix'])

                    net = IPNetwork(pool_config['prefix'])
                    start = net.first
                    stop = net.last
                    for network in pool_networks:
                        if start in network or stop in network:
                            raise ConfigError(f'Prefix for pool "{pool}" is already part of another pool\'s range!')

                    tmp = IPRange(start, stop)
                    pool_networks.append(tmp)

                if 'range' in pool_config:
                    range_config = pool_config['range']
                    if not {'start', 'stop'} <= set(range_config.keys()):
                        raise ConfigError(f'Range start and stop address must be defined for pool "{pool}"!')

                    range_both_ipv4 = is_ipv4(range_config['start']) and is_ipv4(range_config['stop'])
                    range_both_ipv6 = is_ipv6(range_config['start']) and is_ipv6(range_config['stop'])

                    if not (range_both_ipv4 or range_both_ipv6):
                        raise ConfigError(f'Range start and stop must be of the same address family for pool "{pool}"!')

                    if ip_address(range_config['stop']) < ip_address(
                        range_config['start']
                    ):
                        raise ConfigError(
                            f'Range stop address must be greater or equal\n'
                            f'to the range\'s start address for pool "{pool}"!'
                        )

                    range_is_ipv4 = is_ipv4(range_config['start'])
                    range_is_ipv6 = is_ipv6(range_config['start'])

                    start = range_config['start']
                    stop = range_config['stop']
                    for network in pool_networks:
                        if start in network:
                            raise ConfigError(f'Range "{range}" start address "{start}" already part of another pool\'s range!')
                        if stop in network:
                            raise ConfigError(f'Range "{range}" stop address "{stop}" already part of another pool\'s range!')

                    tmp = IPRange(start, stop)
                    pool_networks.append(tmp)

                if 'name_server' in pool_config:
                    if len(pool_config['name_server']) > 2:
                        raise ConfigError(f'Only two name-servers are supported for remote-access pool "{pool}"!')

                    for ns in pool_config['name_server']:
                        v4_addr_and_ns = is_ipv4(ns) and not range_is_ipv4
                        v6_addr_and_ns = is_ipv6(ns) and not range_is_ipv6
                        if v4_addr_and_ns or v6_addr_and_ns:
                           raise ConfigError('Must use both IPv4 or IPv6 addresses for pool prefix/range and name-server addresses!')

                if 'exclude' in pool_config:
                    for exclude in pool_config['exclude']:
                        v4_addr_and_exclude = is_ipv4(exclude) and not range_is_ipv4
                        v6_addr_and_exclude = is_ipv6(exclude) and not range_is_ipv6
                        if v4_addr_and_exclude or v6_addr_and_exclude:
                           raise ConfigError('Must use both IPv4 or IPv6 addresses for pool prefix/range and exclude prefixes!')

        if 'radius' in ipsec['remote_access'] and 'server' in ipsec['remote_access']['radius']:
            for server, server_config in ipsec['remote_access']['radius']['server'].items():
                if 'key' not in server_config:
                    raise ConfigError(f'Missing RADIUS secret key for server "{server}"')

    if 'site_to_site' in ipsec and 'peer' in ipsec['site_to_site']:
        for peer, peer_conf in ipsec['site_to_site']['peer'].items():
            has_default_esp = False
            # Peer name it is swanctl connection name and shouldn't contain dots or colons, T4118
            if bool(re.search(':|\.', peer)):
                raise ConfigError(f'Incorrect peer name "{peer}" '
                                  f'Peer name can contain alpha-numeric letters, hyphen and underscore')

            if 'remote_address' not in peer_conf:
                print(f'You should set correct remote-address "peer {peer} remote-address x.x.x.x"\n')

            if 'default_esp_group' in peer_conf:
                has_default_esp = True
                if 'esp_group' not in ipsec or peer_conf['default_esp_group'] not in ipsec['esp_group']:
                    raise ConfigError(f"Invalid esp-group on site-to-site peer {peer}")

            if 'ike_group' in peer_conf:
                if 'ike_group' not in ipsec or peer_conf['ike_group'] not in ipsec['ike_group']:
                    raise ConfigError(f"Invalid ike-group on site-to-site peer {peer}")
            else:
                raise ConfigError(f"Missing ike-group on site-to-site peer {peer}")

            # verify encryption algorithm compatibility for IKE with VPP
            if ipsec['vpp_ipsec_exists']:
                ike_group = ipsec['ike_group'][peer_conf['ike_group']]
                for proposal, proposal_config in ike_group.get('proposal', {}).items():
                    algs = ['gmac', 'serpent', 'twofish']
                    if any(alg in proposal_config['encryption'] for alg in algs):
                        raise ConfigError(
                            f'Encryption algorithm {proposal_config["encryption"]} cannot be used '
                            f'for IKE proposal {proposal} for site-to-site peer {peer} with VPP'
                        )

            if 'authentication' not in peer_conf or 'mode' not in peer_conf['authentication']:
                raise ConfigError(f"Missing authentication on site-to-site peer {peer}")

            if {'id', 'use_x509_id'} <= set(peer_conf['authentication']):
                raise ConfigError(f"Manually set peer id and use-x509-id are mutually exclusive!")

            if peer_conf['authentication']['mode'] == 'x509':
                if 'x509' not in peer_conf['authentication']:
                    raise ConfigError(f"Missing x509 settings on site-to-site peer {peer}")

                x509 = peer_conf['authentication']['x509']

                if 'ca_certificate' not in x509 or 'certificate' not in x509:
                    raise ConfigError(f"Missing x509 certificates on site-to-site peer {peer}")

                verify_pki_x509(ipsec['pki'], x509)
            elif peer_conf['authentication']['mode'] == 'rsa':
                if 'rsa' not in peer_conf['authentication']:
                    raise ConfigError(f"Missing RSA settings on site-to-site peer {peer}")

                rsa = peer_conf['authentication']['rsa']

                if 'local_key' not in rsa:
                    raise ConfigError(f"Missing RSA local-key on site-to-site peer {peer}")

                if 'remote_key' not in rsa:
                    raise ConfigError(f"Missing RSA remote-key on site-to-site peer {peer}")

                verify_pki_rsa(ipsec['pki'], rsa)

            if 'local_address' not in peer_conf and 'dhcp_interface' not in peer_conf:
                raise ConfigError(f"Missing local-address or dhcp-interface on site-to-site peer {peer}")

            if 'dhcp_interface' in peer_conf:
                dhcp_interface = peer_conf['dhcp_interface']

                verify_interface_exists(ipsec, dhcp_interface)
                dhcp_base = directories['isc_dhclient_dir']

                if not os.path.exists(f'{dhcp_base}/dhclient_{dhcp_interface}.conf'):
                    raise ConfigError(f"Invalid dhcp-interface on site-to-site peer {peer}")

                if 'disable' not in peer_conf:
                    ipsec['dhcp_interfaces'].add(dhcp_interface)

                address = get_dhcp_address(dhcp_interface)
                count = 0
                while not address and count < dhcp_wait_attempts:
                    address = get_dhcp_address(dhcp_interface)
                    count += 1
                    sleep(dhcp_wait_sleep)

                if not address:
                    ipsec['dhcp_no_address'][f'peer_{peer}'] = dhcp_interface
                    print(f"Failed to get address from dhcp-interface on site-to-site peer {peer} -- skipped")
                    continue

            if 'vti' in peer_conf:
                if 'local_address' in peer_conf and 'dhcp_interface' in peer_conf:
                    raise ConfigError(f"A single local-address or dhcp-interface is required when using VTI on site-to-site peer {peer}")

                if 'bind' in peer_conf['vti']:
                    vti_interface = peer_conf['vti']['bind']
                    if not interface_exists(vti_interface):
                        raise ConfigError(f'VTI interface {vti_interface} for site-to-site peer {peer} does not exist!')
                    if 'disable' not in peer_conf:
                        ipsec['enabled_vti_interfaces'].add(vti_interface)

                traffic_selector = peer_conf['vti'].get('traffic_selector', {})
                if 'split_by_family' in traffic_selector:
                    # A tunnel takes precedence over the VTI, so no VTI child SAs would be rendered
                    if 'tunnel' in peer_conf:
                        raise ConfigError(
                            f'split-by-family can not be used on site-to-site peer {peer}, '
                            f'it has a tunnel configured!'
                        )
                    # A family needs a prefix on both sides, no prefixes means the default (both families)
                    local_prefixes = dict_search('local.prefix', traffic_selector)
                    remote_prefixes = dict_search('remote.prefix', traffic_selector)
                    if local_prefixes and remote_prefixes:
                        for family_name, match in (
                            ('IPv4', is_ipv4),
                            ('IPv6', is_ipv6),
                        ):
                            has_local = any(match(p) for p in local_prefixes)
                            has_remote = any(match(p) for p in remote_prefixes)
                            if has_local != has_remote:
                                raise ConfigError(
                                    f'{family_name} traffic-selector on site-to-site peer {peer} needs a local '
                                    f'and a remote prefix when using split-by-family!'
                                )

            if 'vti' not in peer_conf and 'tunnel' not in peer_conf:
                raise ConfigError(f"No VTI or tunnel specified on site-to-site peer {peer}")

            if 'tunnel' in peer_conf:
                for tunnel, tunnel_conf in peer_conf['tunnel'].items():
                    if 'esp_group' not in tunnel_conf and not has_default_esp:
                        raise ConfigError(f"Missing esp-group on tunnel {tunnel} for site-to-site peer {peer}")

                    esp_group_name = tunnel_conf['esp_group'] if 'esp_group' in tunnel_conf else peer_conf['default_esp_group']

                    if esp_group_name not in ipsec.get('esp_group'):
                        raise ConfigError(f"Invalid esp-group on tunnel {tunnel} for site-to-site peer {peer}")

                    esp_group = ipsec['esp_group'][esp_group_name]

                    if 'mode' in esp_group and esp_group['mode'] == 'transport':
                        if 'protocol' in tunnel_conf and ((peer in ['any', '0.0.0.0']) or ('local_address' not in peer_conf or peer_conf['local_address'] in ['any', '0.0.0.0'])):
                            raise ConfigError(f"Fixed local-address or peer required when a protocol is defined with ESP transport mode on tunnel {tunnel} for site-to-site peer {peer}")

                        if ('local' in tunnel_conf and 'prefix' in tunnel_conf['local']) or ('remote' in tunnel_conf and 'prefix' in tunnel_conf['remote']):
                            raise ConfigError(f"Local/remote prefix cannot be used with ESP transport mode on tunnel {tunnel} for site-to-site peer {peer}")

                    # verify ESP encryption algorithm compatibility with VPP
                    # because Marvel plugin for VPP doesn't support all algorithms that Strongswan does
                    if ipsec['vpp_ipsec_exists']:
                        for proposal, proposal_config in esp_group.get('proposal', {}).items():
                            algs = ['aes128', 'aes192', 'aes256', 'aes128gcm128', 'aes192gcm128', 'aes256gcm128']
                            if proposal_config['encryption'] not in algs:
                                raise ConfigError(
                                    f'Encryption algorithm {proposal_config["encryption"]} cannot be used '
                                    f'for ESP proposal {proposal} on tunnel {tunnel} for site-to-site peer {peer} with VPP'
                                )

            # T8136 IPSEC PPK Support
            # PPKs and Childless only works with IKEv2. Check that ike-group is v2 if either option is enabled. Check that PPK ID was actually defined in authentication. Recommend use of childless when using PPKs if not already configured.
            if 'ppk' in peer_conf['authentication']:
                ike = peer_conf['ike_group']
                if dict_search(f'ike_group.{ike}.key_exchange', ipsec) != 'ikev2':
                    raise ConfigError(
                        f'Post-quantum preshared keys must be used with IKEv2! Please configure IKEv2 key-exchange in ike-group "{ike}".'
                    )
                if 'childless' not in peer_conf:
                    Warning(
                        'It is recommended to use childless IKE SAs when using PPKs'
                    )
            if 'childless' in peer_conf:
                ike = peer_conf['ike_group']
                if dict_search(f'ike_group.{ike}.key_exchange', ipsec) != 'ikev2':
                    raise ConfigError(
                        f'Childless IKE SAs be used with IKEv2! Please configure IKEv2 key-exchange in ike-group "{ike}".'
                    )

            # Get the referenced IKE group config
            ike_group_name = peer_conf.get('ike_group')
            ike_group = ipsec['ike_group'].get(ike_group_name, {})

            # 'ikev2-reauth' only valid for IKEv2
            peer_reauth = peer_conf.get('ikev2_reauth')
            reauth_ike_group_configured = (
                peer_reauth == 'inherit' and 'ikev2_reauth' in ike_group
            )
            if peer_reauth == 'yes' or reauth_ike_group_configured:
                if ike_group.get('key_exchange') != 'ikev2':
                    raise ConfigError(
                        'ikev2-reauth requires key-exchange ikev2 in IKE group! '
                        f'Please configure IKEv2 key-exchange in ike-group "{ike_group_name}".'
                    )


def cleanup_pki_files():
    for path in [CERT_PATH, CA_PATH, CRL_PATH, KEY_PATH, PUBKEY_PATH]:
        if not os.path.exists(path):
            continue
        for file in os.listdir(path):
            file_path = os.path.join(path, file)
            if os.path.isfile(file_path):
                os.unlink(file_path)

def generate_pki_files_x509(pki, x509_conf):
    for ca_cert_name in x509_conf['ca_certificate']:
        ca_cert_data = dict_search_args(pki, 'ca', ca_cert_name, 'certificate')
        ca_cert_crls = dict_search_args(pki, 'ca', ca_cert_name, 'crl') or []
        crl_index = 1

        with open(os.path.join(CA_PATH, f'{ca_cert_name}.pem'), 'w') as f:
            f.write(wrap_certificate(ca_cert_data))

        for crl in ca_cert_crls:
            with open(os.path.join(CRL_PATH, f'{ca_cert_name}_{crl_index}.pem'), 'w') as f:
                f.write(wrap_crl(crl))
            crl_index += 1

    cert_name = x509_conf['certificate']
    cert_data = dict_search_args(pki, 'certificate', cert_name, 'certificate')
    key_data = dict_search_args(pki, 'certificate', cert_name, 'private', 'key')
    protected = 'passphrase' in x509_conf

    with open(os.path.join(CERT_PATH, f'{cert_name}.pem'), 'w') as f:
        f.write(wrap_certificate(cert_data))

    with open(os.path.join(KEY_PATH, f'x509_{cert_name}.pem'), 'w') as f:
        f.write(wrap_private_key(key_data, protected))

def generate_pki_files_rsa(pki, rsa_conf):
    local_key_name = rsa_conf['local_key']
    local_key_data = dict_search_args(pki, 'key_pair', local_key_name, 'private', 'key')
    protected = 'passphrase' in rsa_conf
    remote_key_name = rsa_conf['remote_key']
    remote_key_data = dict_search_args(pki, 'key_pair', remote_key_name, 'public', 'key')

    local_key = load_private_key(local_key_data, rsa_conf['passphrase'] if protected else None)

    with open(os.path.join(KEY_PATH, f'rsa_{local_key_name}.pem'), 'w') as f:
        f.write(wrap_private_key(local_key_data, protected))

    with open(os.path.join(PUBKEY_PATH, f'{local_key_name}.pem'), 'w') as f:
        f.write(encode_public_key(local_key.public_key()))

    with open(os.path.join(PUBKEY_PATH, f'{remote_key_name}.pem'), 'w') as f:
        f.write(wrap_public_key(remote_key_data))

def generate(ipsec):
    cleanup_pki_files()

    if not ipsec or 'deleted' in ipsec:
        delete_files = (
            charon_dhcp_conf,
            charon_radius_conf,
            charon_systemd_conf,
            charon_logging_conf,
            interface_conf,
            swanctl_conf,
        )
        for config_file in delete_files:
            if os.path.isfile(config_file):
                os.unlink(config_file)
        render(charon_conf, 'ipsec/charon.j2', {'install_routes': default_install_routes})
        return

    if ipsec['dhcp_interfaces']:
        with open(DHCP_HOOK_IFLIST, 'w') as f:
            f.write(" ".join(ipsec['dhcp_interfaces']))
    elif os.path.exists(DHCP_HOOK_IFLIST):
        os.unlink(DHCP_HOOK_IFLIST)

    for path in [swanctl_dir, CERT_PATH, CA_PATH, CRL_PATH, PUBKEY_PATH]:
        if not os.path.exists(path):
            os.mkdir(path, mode=0o755)

    if not os.path.exists(KEY_PATH):
        os.mkdir(KEY_PATH, mode=0o700)

    if 'l2tp' in ipsec:
        if 'authentication' in ipsec['l2tp'] and 'x509' in ipsec['l2tp']['authentication']:
            generate_pki_files_x509(ipsec['pki'], ipsec['l2tp']['authentication']['x509'])

    if 'remote_access' in ipsec and 'connection' in ipsec['remote_access']:
        for rw, rw_conf in ipsec['remote_access']['connection'].items():
            if f'ra_{rw}' in ipsec['dhcp_no_address']:
                continue

            local_ip = ''
            if 'local_address' in rw_conf:
                local_ip = rw_conf['local_address']
            elif 'dhcp_interface' in rw_conf:
                local_ip = get_dhcp_address(rw_conf['dhcp_interface'])

            ipsec['remote_access']['connection'][rw]['local_address'] = local_ip

            if 'authentication' in rw_conf and 'x509' in rw_conf['authentication']:
                generate_pki_files_x509(ipsec['pki'], rw_conf['authentication']['x509'])

    if 'site_to_site' in ipsec and 'peer' in ipsec['site_to_site']:
        DEFAULT_TS_PREFIX = 'dynamic'

        for peer, peer_conf in ipsec['site_to_site']['peer'].items():
            if f'peer_{peer}' in ipsec['dhcp_no_address']:
                continue

            if peer_conf['authentication']['mode'] == 'x509':
                generate_pki_files_x509(ipsec['pki'], peer_conf['authentication']['x509'])
            elif peer_conf['authentication']['mode'] == 'rsa':
                generate_pki_files_rsa(ipsec['pki'], peer_conf['authentication']['rsa'])

            local_ip = ''
            if 'local_address' in peer_conf:
                local_ip = peer_conf['local_address']
            elif 'dhcp_interface' in peer_conf:
                local_ip = get_dhcp_address(peer_conf['dhcp_interface'])

            ipsec['site_to_site']['peer'][peer]['local_address'] = local_ip

            if 'tunnel' in peer_conf:
                for tunnel, tunnel_conf in peer_conf['tunnel'].items():
                    local_prefixes = dict_search_args(tunnel_conf, 'local', 'prefix')
                    remote_prefixes = dict_search_args(tunnel_conf, 'remote', 'prefix')

                    if not local_prefixes or not remote_prefixes:
                        continue

                    passthrough = None

                    for local_prefix in local_prefixes:
                        if local_prefix == DEFAULT_TS_PREFIX:
                            continue

                        for remote_prefix in remote_prefixes:
                            if remote_prefix == DEFAULT_TS_PREFIX:
                                continue

                            local_net = ipaddress.ip_network(local_prefix)
                            remote_net = ipaddress.ip_network(remote_prefix)
                            if local_net.subnet_of(remote_net):
                                if passthrough is None:
                                    passthrough = []
                                passthrough.append(local_prefix)

                    ipsec['site_to_site']['peer'][peer]['tunnel'][tunnel]['passthrough'] = passthrough

        # auth psk <tag> dhcp-interface <xxx>
        if jmespath.search('authentication.psk.*.dhcp_interface', ipsec):
            for psk, psk_config in ipsec['authentication']['psk'].items():
                if 'dhcp_interface' in psk_config:
                    for iface in psk_config['dhcp_interface']:
                        id = get_dhcp_address(iface)
                        if id:
                            ipsec['authentication']['psk'][psk]['id'].append(id)

    render(charon_conf, 'ipsec/charon.j2', ipsec)
    render(charon_dhcp_conf, 'ipsec/charon/dhcp.conf.j2', ipsec)
    render(charon_radius_conf, 'ipsec/charon/eap-radius.conf.j2', ipsec)
    render(charon_systemd_conf, 'ipsec/charon_systemd.conf.j2', ipsec)
    render(charon_logging_conf, 'ipsec/charon_logging.conf.j2', ipsec)
    render(interface_conf, 'ipsec/interfaces_use.conf.j2', ipsec)
    render(swanctl_conf, 'ipsec/swanctl.conf.j2', ipsec)


def apply(ipsec):
    systemd_service = 'strongswan.service'
    if not ipsec or 'deleted' in ipsec:
        call(f'systemctl stop {systemd_service}')
        remove_vti_updown_db()
    else:
        if 'restart_required' in ipsec:
            call(f'systemctl restart {systemd_service}')
        else:
            call(f'systemctl reload-or-restart {systemd_service}')
        if ipsec['enabled_vti_interfaces']:
            with open_vti_updown_db_for_create_or_update() as db:
                db.removeAllOtherInterfaces(ipsec['enabled_vti_interfaces'])
                db.setPersistentInterfaces(ipsec['persistent_vti_interfaces'])
                db.commit(lambda interface: ipsec['vti_interface_dicts'][interface])
        else:
            remove_vti_updown_db()
    if ipsec:
        if ipsec.get('nhrp_exists', False):
            try:
                call_dependents()
            except ConfigError:
                # Ignore config errors on dependent due to being called too early. Example:
                # ConfigError("ConfigError('Interface ethN requires an IP address!')")
                pass

if __name__ == '__main__':
    try:
        ipsec = get_config()
        verify(ipsec)
        generate(ipsec)
        apply(ipsec)
    except ConfigError as e:
        print(e)
        exit(1)
