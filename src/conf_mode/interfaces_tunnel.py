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
from sys import exit
from typing import NamedTuple
import ipaddress
from vyos.config import Config
from vyos.configdict import get_interface_dict
from vyos.configdict import is_node_changed
from vyos.configdict import is_vrf_changed
from vyos.configdep import set_dependents
from vyos.configdep import call_dependents
from vyos.configverify import verify_address
from vyos.configverify import verify_bridge_delete
from vyos.configverify import verify_source_interface
from vyos.configverify import verify_mtu_ipv6
from vyos.configverify import verify_mirror_redirect
from vyos.configverify import verify_vrf
from vyos.configverify import verify_tunnel
from vyos.configverify import verify_bond_bridge_member
from vyos.ifconfig import Interface
from vyos.ifconfig import TunnelIf
from vyos.utils.dict import dict_search
from vyos.utils.network import get_interface_config
from vyos.utils.network import interface_exists
from vyos import ConfigError
from vyos import airbag
airbag.enable()


class TunnelIdentity(NamedTuple):
    local: str | None
    remote: str | None
    source_interface: str | None
    key: int | None


def tunnel_key_value(key):
    """
    iproute2 hands a GRE key to strtoul(3) with base 0, so a leading zero makes
    it octal - "010" reaches the Kernel as 8, and "00" as the same zero as "0".
    The numeric validator accepts those spellings, thus a key must be compared
    as the value the Kernel stores and not as the string the CLI carries.

    Raises ValueError for a spelling strtoul(3) stops short of, e.g. "08",
    which iproute2 refuses outright.
    """
    if key is None:
        return None
    if len(key) > 1 and key.startswith('0'):
        return int(key, 8)
    return int(key, 10)


def tunnel_identity(conf):
    """
    The Kernel identifies a GRE tunnel by the tuple of local address, remote
    address, source-interface and key, see ip_tunnel_find() in
    net/ipv4/ip_tunnel.c. Two tunnels of the same encapsulation collide if
    these tuples match.

    An unconfigured endpoint is stored as the any address, so "0.0.0.0" and
    "::" compare equal to an endpoint which is not set at all. A zero GRE key
    only fails to make a tunnel unique when neither a local nor a remote
    address is set - ip_tunnel_lookup() then ends in a loop which compares the
    key without testing the flag saying that a key is set at all. A tunnel
    which carries an address is matched before that, by ip_tunnel_key_match(),
    where a zero key and an unset key differ.
    """
    local = dict_search('source_address', conf)
    if local in ['0.0.0.0', '::']:
        local = None
    remote = dict_search('remote', conf)
    if remote in ['0.0.0.0', '::']:
        remote = None
    source_interface = dict_search('source_interface', conf)
    key = tunnel_key_value(dict_search('parameters.ip.key', conf))
    if local is None and remote is None and key == 0:
        key = None
    return TunnelIdentity(local, remote, source_interface, key)


def tunnel_endpoints_differ(tunnel, kernel):
    """
    The Kernel binds a tunnel to the ifindex of its source-interface, which
    changes when that interface is re-created, and a failed commit can leave
    another source-address or remote behind. Only configured values are
    compared, as "ip tunnel change" keeps any value it is not handed.
    """
    info = dict_search('linkinfo.info_data', kernel) or {}
    # a vanished ifindex reads "if<index>"
    if 'source_interface' in tunnel:
        if info.get('link') != tunnel['source_interface']:
            return True
    for cli_key, kernel_key in [('source_address', 'local'), ('remote', 'remote')]:
        if cli_key not in tunnel:
            continue
        address = ipaddress.ip_address(tunnel[cli_key])
        current = info.get(kernel_key, 'any')
        if current == 'any':
            if not address.is_unspecified:
                return True
        elif ipaddress.ip_address(current) != address:
            return True
    return False


def get_config(config=None):
    """
    Retrieve CLI config as dictionary. Dictionary can never be empty, as at least
    the interface name will be added or a deleted flag
    """
    if config:
        conf = config
    else:
        conf = Config()
    base = ['interfaces', 'tunnel']
    ifname, tunnel = get_interface_dict(conf, base)

    if 'deleted' not in tunnel:
        tmp = is_node_changed(conf, base + [ifname, 'encapsulation'])
        if tmp: tunnel.update({'encapsulation_changed': {}})

        # Changing an ipip6 or ip6ip6 tunnel makes the Kernel recalculate its
        # MTU, so only change the tunnel when one of its options was changed
        for cli_option in [
            'source-address',
            'source-interface',
            'remote',
            'parameters',
        ]:
            if is_node_changed(conf, base + [ifname, cli_option]):
                tunnel.update({'options_changed': {}})
                break

        # "ip tunnel change" keeps any endpoint it is not handed, a removed
        # one is only cleared by re-creating the tunnel
        for cli_option in ['source-address', 'source-interface', 'remote']:
            if (is_node_changed(conf, base + [ifname, cli_option]) and
                cli_option.replace('-', '_') not in tunnel):
                tunnel.update({'endpoint_removed': {}})

        tmp = is_node_changed(conf, base + [ifname, 'parameters', 'ip', 'key'])
        if tmp: tunnel.update({'key_changed': {}})

        # We also need to inspect other configured tunnels as there are Kernel
        # restrictions where we need to comply. E.g. GRE tunnel key can't be used
        # twice, or with multiple GRE tunnels to the same location we must specify
        # a GRE key
        conf.set_level(base)
        tunnel['other_tunnels'] = conf.get_config_dict([], key_mangling=('-', '_'),
                                                      get_first_key=True,
                                                      no_tag_node_value_mangle=True)
        # delete our own instance from this dict
        ifname = tunnel['ifname']
        del tunnel['other_tunnels'][ifname]
        # if only one tunnel is present on the system, no need to keep this key
        if len(tunnel['other_tunnels']) == 0:
            del tunnel['other_tunnels']

    # We must check if our interface is configured to be a DMVPN member
    nhrp_base = ['protocols', 'nhrp', 'tunnel']
    conf.set_level(nhrp_base)
    nhrp = conf.get_config_dict([], key_mangling=('-', '_'), get_first_key=True)
    if nhrp: tunnel.update({'nhrp' : list(nhrp.keys())})

    if 'encapsulation' in tunnel and tunnel['encapsulation'] not in ['erspan', 'ip6erspan']:
        del tunnel['parameters']['erspan']

    # Check vrf membership, to ensure firewall is updated
    if is_vrf_changed(conf, ifname):
        set_dependents('firewall', conf)

    return tunnel

def verify(tunnel):
    if 'deleted' in tunnel:
        verify_bridge_delete(tunnel)

        if 'nhrp' in tunnel and tunnel['ifname'] in tunnel['nhrp']:
            raise ConfigError('Tunnel used for NHRP, it cannot be deleted!')

        return None
    if 'nhrp' in tunnel:
        if 'address' in tunnel:
            address_list = dict_search('address', tunnel)
            for tunip in address_list:
                if ipaddress.ip_network(tunip, strict=False).prefixlen != 32:
                    raise ConfigError(
                        'Tunnel is used for NHRP, Netmask should be /32!')

    verify_tunnel(tunnel)

    # The key is handed to iproute2 verbatim, which parses it with strtoul(3)
    # and base 0 - a leading zero thus makes it octal, where "8" and "9" carry
    # no meaning. iproute2 refuses such a value and the tunnel is never created,
    # so name it here instead of failing when the interface is brought up
    tmp = dict_search('parameters.ip.key', tunnel)
    try:
        tunnel_key_value(tmp)
    except ValueError:
        raise ConfigError(
            f'"parameters ip key {tmp}" is invalid for {tunnel["ifname"]} - a '
            'leading zero makes the key octal, where "8" and "9" are no digits'
        )

    if tunnel['encapsulation'] in ['erspan', 'ip6erspan']:
        if dict_search('parameters.ip.key', tunnel) == None:
            raise ConfigError('ERSPAN requires ip key parameter!')

        # this is a default field
        ver = int(tunnel['parameters']['erspan']['version'])
        if ver == 1:
            if 'hw_id' in tunnel['parameters']['erspan']:
                raise ConfigError('ERSPAN version 1 does not support hw-id!')
            if 'direction' in tunnel['parameters']['erspan']:
                raise ConfigError('ERSPAN version 1 does not support direction!')
        elif ver == 2:
            if 'idx' in tunnel['parameters']['erspan']:
                raise ConfigError('ERSPAN version 2 does not index parameter!')
            if 'direction' not in tunnel['parameters']['erspan']:
                raise ConfigError('ERSPAN version 2 requires direction to be set!')

    # If tunnel source is any and gre key is not set. A zero key is accepted
    # for backwards compatibility - it only fails to identify a tunnel which
    # carries no remote either, and the collision check below refuses that
    # as soon as a second such tunnel exists
    interface = tunnel['ifname']
    if (
        tunnel['encapsulation'] in ['gre']
        and dict_search('source_address', tunnel) == '0.0.0.0'
        and dict_search('parameters.ip.key', tunnel) == None
    ):
        raise ConfigError(
            f'"parameters ip key" must be set for {interface} when '
            'encapsulation is GRE!'
        )

    gre_encapsulations = ['gre', 'gretap']
    if tunnel['encapsulation'] in gre_encapsulations and 'other_tunnels' in tunnel:
        # Check pairs tunnel source-address/encapsulation/key with exists tunnels.
        # Prevent the same key for 2 tunnels with same source-address/encap. T2920
        ours = tunnel_identity(tunnel)
        for o_tunnel, o_tunnel_conf in tunnel['other_tunnels'].items():
            # no match on encapsulation - bail out. The Kernel keeps gre and
            # gretap tunnels in tables of their own, so they never collide
            if o_tunnel_conf['encapsulation'] != tunnel['encapsulation']:
                continue

            try:
                theirs = tunnel_identity(o_tunnel_conf)
            except ValueError:
                # iproute2 will not take their key, so the Kernel never holds
                # that tunnel and it cannot collide with ours
                continue
            if ours != theirs:
                continue

            # Remember whether a zero key was configured, the error message
            # differs from the one for a tunnel carrying no key at all. Both
            # keys parse, an unparsable one leaves the loop above
            zero_key = 0 in [
                tunnel_key_value(dict_search('parameters.ip.key', tunnel)),
                tunnel_key_value(dict_search('parameters.ip.key', o_tunnel_conf)),
            ]

            if ours.key is not None:
                # Prevent the same key for 2 tunnels sharing both endpoints. T2920
                # Report the source as configured and not as normalised,
                # else an "any" source-address would render as "None".
                # One of both is always present, see verify_tunnel()
                tmp = dict_search('source_address', tunnel) or ours.source_interface
                raise ConfigError(
                    f'Key "{ours.key}" for source "{tmp}" is already used '
                    f'for tunnel "{o_tunnel}"!'
                )

            # A keyless tunnel never collides with a keyed one, as the Kernel
            # only matches a tunnel carrying no key against another tunnel
            # carrying no key, see ip_tunnel_key_match() in
            # include/net/ip_tunnels.h. Tuple equality already requires that.

            # If no IP GRE key is defined we cannot have more than one GRE tunnel
            # bound to any one interface/IP address and the same remote. This will
            # result in a OS  PermissionError: add tunnel "gre0" failed: File exists

            # Name what the two tunnels really have in common. An "any"
            # source-address normalises to None and cannot pick the noun,
            # and a tunnel carrying no source-interface always has a
            # source-address, see verify_tunnel()
            tmp = 'source-address'
            if ours.source_interface is not None:
                tmp = 'source-interface'
            if zero_key:
                raise ConfigError(
                    'A zero "ip key" parameter cannot be told apart from '
                    'an unset one - use a non-zero key to run more than '
                    f'one GRE based tunnel on the same {tmp} as "{o_tunnel}"'
                )
            raise ConfigError(
                'Missing required "ip key" parameter when running more '
                f'than one GRE based tunnel on the same {tmp}'
            )

    # Keys are not allowed with ipip and sit tunnels
    if tunnel['encapsulation'] in ['ipip', 'sit']:
        if dict_search('parameters.ip.key', tunnel) != None:
            raise ConfigError('Keys are not allowed with ipip and sit tunnels!')

    verify_mtu_ipv6(tunnel)
    verify_address(tunnel)
    verify_vrf(tunnel)
    verify_bond_bridge_member(tunnel)
    verify_mirror_redirect(tunnel)

    if 'source_interface' in tunnel:
        verify_source_interface(tunnel)

    # TTL != 0 and nopmtudisc are incompatible, parameters and ip use default
    # values, thus the keys are always present.
    if dict_search('parameters.ip.no_pmtu_discovery', tunnel) != None:
        if dict_search('parameters.ip.ttl', tunnel) != '0':
            raise ConfigError('Disabled PMTU requires TTL set to "0"!')
        if tunnel['encapsulation'] in ['ipip6', 'ip6ip6', 'ip6gre']:
            raise ConfigError('Cannot disable PMTU discovery for given encapsulation')

    if dict_search('parameters.ip.ignore_df', tunnel) != None:
        if tunnel['encapsulation'] not in ['gretap']:
            raise ConfigError('Option ignore-df can only be used on GRETAP tunnels!')

        if dict_search('parameters.ip.no_pmtu_discovery', tunnel) == None:
            raise ConfigError('Option ignore-df requires path MTU discovery to be disabled!')


def generate(tunnel):
    return None

def apply(tunnel):
    interface = tunnel['ifname']
    # If a gretap tunnel is already existing we cannot "simply" change local or
    # remote addresses. This returns "Operation not supported" by the Kernel.
    # There is no other solution to destroy and recreate the tunnel.
    encap = ''
    remote = ''
    tmp = get_interface_config(interface)
    if tmp:
        encap = dict_search('linkinfo.info_kind', tmp)
        remote = dict_search('linkinfo.info_data.remote', tmp)

    # The Kernel refuses to add a remote to a tunnel in place (mGRE -> GRE).
    # Change a tunnel without remote in place otherwise, re-creating it would
    # flush the NHRP cache of a DMVPN hub.
    remote_added = (remote == 'any' and 'remote' in tunnel and
                    not ipaddress.ip_address(tunnel['remote']).is_unspecified)

    if ('deleted' in tunnel or 'encapsulation_changed' in tunnel or encap in
        ['gretap', 'ip6gretap', 'erspan', 'ip6erspan'] or remote_added or
        'key_changed' in tunnel or 'endpoint_removed' in tunnel):
        if interface_exists(interface):
            tmp = Interface(interface)
            tmp.remove()
        if 'deleted' in tunnel:
            # run the dependents and return
            call_dependents()
            return None
    elif tmp and tunnel_endpoints_differ(tunnel, tmp):
        tunnel.update({'options_changed': {}})

    tun = TunnelIf(**tunnel)
    tun.update(tunnel)

    # run the dependents
    call_dependents()

    return None

if __name__ == '__main__':
    try:
        c = get_config()
        generate(c)
        verify(c)
        apply(c)
    except ConfigError as e:
        print(e)
        exit(1)
