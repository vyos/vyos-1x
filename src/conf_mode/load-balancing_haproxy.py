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

from ipaddress import ip_address
from ipaddress import ip_interface
from sys import exit
from shutil import rmtree
from netifaces import interfaces  # pylint: disable = no-name-in-module

from vyos.defaults import systemd_services
from vyos.config import Config
from vyos.configdict import is_node_changed
from vyos.configverify import verify_pki_certificate
from vyos.configverify import verify_pki_ca_certificate
from vyos.configverify import verify_vrf
from vyos.utils.boot import boot_configuration_complete
from vyos.utils.dict import dict_search
from vyos.utils.process import call
from vyos.utils.network import check_port_availability
from vyos.utils.network import is_listen_port_bind_service
from vyos.utils.network import is_addr_assigned
from vyos.utils.network import is_intf_addr_assigned
from vyos.utils.network import is_ipv6_link_local
from vyos.utils.network import get_interfaces_by_ip
from vyos.utils.network import get_interface_config
from vyos.utils.network import get_interface_vrf
from vyos.utils.network import is_ipv6_tentative
from vyos.utils.misc import wait_for
from vyos.pki import find_chain
from vyos.pki import load_certificate
from vyos.pki import load_private_key
from vyos.pki import encode_certificate
from vyos.pki import encode_private_key
from vyos.template import is_ipv6
from vyos.template import render
from vyos.utils.file import write_file
from vyos import ConfigError
from vyos import airbag
airbag.enable()

load_balancing_dir = '/run/haproxy'
load_balancing_conf_file = f'{load_balancing_dir}/haproxy.cfg'
systemd_override = '/run/systemd/system/haproxy.service.d/10-override.conf'

def get_config(config=None):
    if config:
        conf = config
    else:
        conf = Config()

    base = ['load-balancing', 'haproxy']
    if not conf.exists(base):
        return None
    lb = conf.get_config_dict(base,
                              get_first_key=True,
                              key_mangling=('-', '_'),
                              no_tag_node_value_mangle=True,
                              with_recursive_defaults=True,
                              with_pki=True)

    # A reload keeps the process in its old VRF - "ip vrf exec" only applies on start
    if is_node_changed(conf, base + ['vrf']):
        lb.update({'restart_required': {}})

    # Virtual addresses of enabled VRRP groups. keepalived adds them later (on
    # boot, or when this router becomes master), so they are allowed as
    # listen-address even if not assigned yet
    vrrp_addresses = {}
    ha = conf.get_config_dict(
        ['high-availability'],
        key_mangling=('-', '_'),
        get_first_key=True,
        no_tag_node_value_mangle=True,
    )
    if 'disable' not in ha:
        for group_config in (dict_search('vrrp.group', ha) or {}).values():
            if 'disable' in group_config:
                continue
            for node in ['address', 'excluded_address']:
                for vip, vip_config in group_config.get(node, {}).items():
                    # keepalived adds the address to this interface
                    vip_interface = (vip_config or {}).get(
                        'interface', group_config.get('interface')
                    )
                    vrrp_addresses.setdefault(str(ip_interface(vip).ip), []).append(
                        vip_interface
                    )
    if vrrp_addresses:
        lb['vrrp_address'] = vrrp_addresses

    return lb


def is_port_free_on_address(address, port, vrf=None):
    """Try to bind TCP "address:port" in "vrf" - the kernel decides if another
    socket blocks it. The address does not have to be assigned yet."""
    import socket

    family = socket.AF_INET6 if is_ipv6(address) else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        # Allow binding an address that is not on the router yet
        sock.setsockopt(socket.IPPROTO_IP, getattr(socket, 'IP_FREEBIND', 15), 1)
        if vrf:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, vrf.encode())
        try:
            sock.bind((address, port))
        except OSError:
            return False
    return True


def is_listen_address_assigned(address, interface, vrf):
    """Check if a listen-address can be bound now"""
    if interface:
        # HAProxy binds this address to the given interface, so check it on
        # that interface instead of in the VRF
        return is_intf_addr_assigned(interface, address)
    if ip_address(address).is_unspecified:
        # A wildcard address (0.0.0.0, ::) is on no interface, HAProxy binds
        # it without one
        return True
    # Any other address must exist in the HAProxy VRF, unless binding to a
    # non-local address is allowed
    return is_addr_assigned(address, vrf=vrf, allow_nonlocal=True)


def get_vip_interface_vrf(ifname):
    """VRF a VRRP virtual address on "ifname" is added in"""
    tmp = get_interface_config(ifname)
    # A VRF device belongs to the VRF it defines
    if dict_search('linkinfo.info_kind', tmp) == 'vrf':
        return ifname
    return get_interface_vrf(tmp)


def verify_unassigned_listen_address(lb, listen_address, address, interface, port, vrf):
    """Raise ConfigError unless a listen-address that cannot be bound now may
    still be used"""
    # On boot the address may come later (DHCP lease, VRRP master), so do not
    # drop the whole config
    if not boot_configuration_complete():
        return
    # A VRRP virtual address is added later by keepalived. Check that nothing
    # else blocks it once it is there
    if not interface and address in lb.get('vrrp_address', {}):
        # HAProxy can only bind it if keepalived adds it in the HAProxy VRF
        if not any(
            vip_interface in interfaces()
            and get_vip_interface_vrf(vip_interface) == (vrf or 'default')
            for vip_interface in lb['vrrp_address'][address]
        ):
            raise ConfigError(
                f'listen-address "{listen_address}" is a VRRP address on an '
                'interface outside the HAProxy VRF!'
            )
        if not is_port_free_on_address(
            address, port, vrf
        ) and not is_listen_port_bind_service(port, 'haproxy', address=address):
            raise ConfigError(f'TCP port "{port}" is used by another service')
        return
    raise ConfigError(
        f'listen-address "{listen_address}" not assigned on any interface!'
    )


def verify(lb):
    if not lb:
        return None

    if 'backend' not in lb or 'service' not in lb:
        raise ConfigError('Both "service" and "backend" must be configured!')

    verify_vrf(lb)
    # "default" is the default routing table, not a VRF device to bind to
    vrf = lb.get('vrf') if lb.get('vrf') != 'default' else None

    for front, front_config in lb['service'].items():
        if 'port' not in front_config:
            raise ConfigError(f'"{front} service port" must be configured!')

        # Check if bind 'listen-address:port' are used by another service
        listen_addresses = front_config.get('listen_address') or {}
        listen_port = int(front_config['port'])
        if listen_addresses:
            for listen_address in listen_addresses:
                # Split "fe80::1%eth0" into address and interface
                address, _, interface = listen_address.partition('%')
                # Use the canonical form, e.g. "FD43:1::1" -> "fd43:1::1", as
                # some checks below compare the address as text
                try:
                    address = str(ip_address(address))
                except ValueError:
                    raise ConfigError(
                        f'listen-address "{listen_address}" must be an address '
                        'without a prefix length!'
                    )
                if interface:
                    # Must be an existing interface name
                    if interface not in interfaces():
                        raise ConfigError(f'Interface "{interface}" does not exist!')
                    bind_vrf = None
                elif is_ipv6_link_local(address):
                    # A link-local address cannot be bound without an interface
                    raise ConfigError(
                        f'listen-address "{address}" is link-local and needs '
                        'an interface, e.g. "fe80::1%eth0"!'
                    )
                else:
                    bind_vrf = vrf

                if not is_listen_address_assigned(address, interface, vrf):
                    verify_unassigned_listen_address(
                        lb, listen_address, address, interface, listen_port, vrf
                    )
                    continue

                # A new IPv6 address (e.g. added in the same commit, or on boot)
                # is tentative and cannot be bound for about a second - wait
                # until one of its instances is usable. Without an interface
                # HAProxy can bind it through any interface that has it.
                if is_ipv6(address):
                    if interface:
                        ifnames = [interface]
                    else:
                        ifnames = get_interfaces_by_ip(address, vrf=vrf)
                    if ifnames and not wait_for(
                        # An instance that is gone is not tentative either
                        lambda: any(
                            is_intf_addr_assigned(intf, address)
                            and not is_ipv6_tentative(intf, address)
                            for intf in ifnames
                        ),
                        interval=0.2,
                        timeout=5,
                    ):
                        # On boot DAD may take longer (e.g. link still down),
                        # do not drop the whole config
                        if not boot_configuration_complete():
                            continue
                        # Removed during the wait, e.g. by DAD
                        if not is_listen_address_assigned(address, interface, vrf):
                            verify_unassigned_listen_address(
                                lb, listen_address, address, interface, listen_port, vrf
                            )
                            continue
                        raise ConfigError(
                            f'listen-address "{listen_address}" is not usable, IPv6 '
                            'duplicate address detection did not finish or failed!'
                        )

                port_availability = check_port_availability(
                    listen_address, listen_port, 'tcp', vrf=bind_vrf
                )
                # A wildcard replaces any HAProxy listener on this port, like
                # a service without listen-address
                port_bind_service = is_listen_port_bind_service(
                    listen_port,
                    'haproxy',
                    address=None if ip_address(address).is_unspecified else address,
                )
                if not port_availability and not port_bind_service:
                    # The address may be gone since it was checked above, e.g.
                    # removed by DAD or expired - that is no port conflict
                    if not is_listen_address_assigned(address, interface, vrf):
                        verify_unassigned_listen_address(
                            lb, listen_address, address, interface, listen_port, vrf
                        )
                        continue
                    raise ConfigError(
                        f'TCP port "{listen_port}" on address "{listen_address}" is used by another service'
                    )
        else:
            # Verify listen port for all IP addresses
            port_availability = check_port_availability(
                None, listen_port, 'tcp', vrf=vrf
            )
            port_bind_service = is_listen_port_bind_service(listen_port, 'haproxy')
            if not port_availability and not port_bind_service:
                raise ConfigError(
                    f'TCP port "{listen_port}" is used by another service'
                )

        if 'http_compression' in front_config:
            if front_config['mode'] != 'http':
                raise ConfigError(f'service {front} must be set to http mode to use http-compression!')
            if len(front_config['http_compression']['mime_type']) == 0:
                raise ConfigError(f'service {front} must have at least one mime-type configured to use'
                                  f'http_compression!')

        for cert in dict_search('ssl.certificate', front_config) or []:
            verify_pki_certificate(lb, cert)

    for back, back_config in lb['backend'].items():
        if 'http_check' in back_config:
            http_check = back_config['http_check']
            if 'expect' in http_check and 'status' in http_check['expect'] and 'string' in http_check['expect']:
                raise ConfigError('"expect status" and "expect string" cannot be configured together!')

        if 'health_check' in back_config:
            if back_config['mode'] != 'tcp':
                raise ConfigError(f'backend "{back}" can only be configured with {back_config["health_check"]} ' +
                                  'health-check whilst in TCP mode!')
            if 'http_check' in back_config:
                raise ConfigError(f'backend "{back}" cannot be configured with both http-check and health-check!')

        if 'server' not in back_config:
            raise ConfigError(f'"{back} server" must be configured!')

        for bk_server, bk_server_conf in back_config['server'].items():
            if 'address' not in bk_server_conf or 'port' not in bk_server_conf:
                raise ConfigError(f'"backend {back} server {bk_server} address and port" must be configured!')

            if {'send_proxy', 'send_proxy_v2'} <= set(bk_server_conf):
                raise ConfigError(f'Cannot use both "send-proxy" and "send-proxy-v2" for server "{bk_server}"')

        if 'ssl' in back_config:
            if {'no_verify', 'ca_certificate'} <= set(back_config['ssl']):
                raise ConfigError(f'backend {back} cannot have both ssl options no-verify and ca-certificate set!')

            if 'checks_only' in back_config['ssl']:
                if not {'no_verify', 'ca_certificate'} & set(back_config['ssl']):
                    raise ConfigError(
                        f'backend {back} ssl option checks-only requires no-verify or ca-certificate!'
                    )
                if not any(
                    'check' in server for server in back_config['server'].values()
                ):
                    raise ConfigError(
                        f'backend {back} ssl option checks-only requires at least one server with check enabled!'
                    )

            tmp = dict_search('ssl.ca_certificate', back_config)
            if tmp: verify_pki_ca_certificate(lb, tmp)

    # Check if http-response-headers are configured in any frontend/backend where mode != http
    for group in ['service', 'backend']:
        for config_name, config in lb[group].items():
            if 'http_response_headers' in config and config['mode'] != 'http':
                raise ConfigError(f'{group} {config_name} must be set to http mode to use http-response headers!')

    for group in ['service', 'backend']:
        for config_name, config in lb[group].items():
            if 'http2' in config.get('alpn', []) and config['mode'] != 'http':
                raise ConfigError(f'{group} {config_name} must be set to http mode to use alpn http2!')

    # Without TLS there is no ALPN to negotiate the protocol with the server
    for config_name, config in lb['backend'].items():
        if {'http1.1', 'http2'} <= set(config.get('alpn', [])):
            ssl = config.get('ssl', {})
            if 'checks_only' in ssl or not {'no_verify', 'ca_certificate'} & set(ssl):
                raise ConfigError(f'backend {config_name} requires ssl to use both alpn '
                                  'http1.1 and http2, select only one protocol!')

    # Check if http-server-close is configured in any backend where mode != http
    for config_name, config in lb['backend'].items():
        if 'http_server_close' in config and config['mode'] != 'http':
            raise ConfigError(f'backend {config_name} must be set to http mode to use http-server-close!')


def generate(lb):
    if not lb:
        # Delete generated config files
        config_files = [load_balancing_conf_file, systemd_override]
        for file in config_files:
            if os.path.isfile(file):
                os.unlink(file)
        # Delete old directories
        if os.path.isdir(load_balancing_dir):
            rmtree(load_balancing_dir, ignore_errors=True)

        return None

    # Create load-balance dir
    if not os.path.isdir(load_balancing_dir):
        os.mkdir(load_balancing_dir)

    loaded_ca_certs = {load_certificate(cert_data['certificate'])
        for _, cert_data in dict_search('pki.ca', lb, default={}).items()}

    # SSL Certificates for frontend
    for front, front_config in lb['service'].items():
        if 'ssl' not in front_config:
            continue

        if 'certificate' in front_config['ssl']:
            cert_names = front_config['ssl']['certificate']

            for cert_name in cert_names:
                pki_cert = lb['pki']['certificate'][cert_name]
                cert_file_path = os.path.join(load_balancing_dir, f'{cert_name}.pem')
                cert_key_path = os.path.join(load_balancing_dir, f'{cert_name}.pem.key')

                loaded_pki_cert = load_certificate(pki_cert['certificate'])
                cert_full_chain = find_chain(loaded_pki_cert, loaded_ca_certs)

                write_file(cert_file_path,
                   '\n'.join(encode_certificate(c) for c in cert_full_chain))

                if 'private' in pki_cert and 'key' in pki_cert['private']:
                    loaded_key = load_private_key(pki_cert['private']['key'], passphrase=None, wrap_tags=True)
                    key_pem = encode_private_key(loaded_key, passphrase=None)
                    write_file(cert_key_path, key_pem)

    # SSL Certificates for backend
    for back, back_config in lb['backend'].items():
        if 'ssl' not in back_config:
            continue

        if 'ca_certificate' in back_config['ssl']:
            ca_name = back_config['ssl']['ca_certificate']
            ca_cert_file_path = os.path.join(load_balancing_dir, f'{ca_name}.pem')
            ca_chains = []

            pki_ca_cert = lb['pki']['ca'][ca_name]
            loaded_ca_cert = load_certificate(pki_ca_cert['certificate'])
            ca_full_chain = find_chain(loaded_ca_cert, loaded_ca_certs)
            ca_chains.append('\n'.join(encode_certificate(c) for c in ca_full_chain))
            write_file(ca_cert_file_path, '\n'.join(ca_chains))

    render(load_balancing_conf_file, 'load-balancing/haproxy.cfg.j2', lb)
    render(systemd_override, 'load-balancing/override_haproxy.conf.j2', lb)

    return None


def apply(lb):
    action = 'stop'
    if lb:
        action = 'restart' if 'restart_required' in lb else 'reload-or-restart'
    call('systemctl daemon-reload')
    call(f'systemctl {action} {systemd_services["haproxy"]}')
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
