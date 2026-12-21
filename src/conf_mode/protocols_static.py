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

from ipaddress import IPv4Network
from sys import exit
from sys import argv
import os

from vyos.config import Config
from vyos.configverify import has_frr_protocol_in_dict
from vyos.configverify import verify_common_route_maps
from vyos.configverify import verify_vrf
from vyos.frrender import get_dhcp_route_interfaces
from vyos.frrender import get_frrender_dict
from vyos.utils.dict import dict_search
from vyos.xml_ref import default_value
from vyos.utils.file import write_file
from vyos.template import render
from vyos import ConfigError
from vyos.vpp.config_resource_checks.capacity import ResourceCheck
from vyos import airbag
from vyos import defaults
airbag.enable()

config_file = '/etc/iproute2/rt_tables.d/vyos-static.conf'
DHCP_HOOK_IFLIST = defaults.static_route_dhcp_interfaces_path

def get_config(config=None):
    if config:
        conf = config
    else:
        conf = Config()

    config_dict = get_frrender_dict(conf, argv)
    # VPP resources this change takes without restarting VPP
    config_dict['vpp_resource_check'] = ResourceCheck.for_runtime(conf)
    return config_dict

def verify(config_dict):
    if not has_frr_protocol_in_dict(config_dict, 'static'):
        return None

    vrf = None
    if 'vrf_context' in config_dict:
        vrf = config_dict['vrf_context']

    # equivalent of the C foo ? 'a' : 'b' statement
    static = vrf and dict_search(f'vrf.name.{vrf}.protocols.static',
                                 config_dict) or config_dict['static']
    static['policy'] = config_dict['policy']

    verify_common_route_maps(static)

    for route in ['route', 'route6']:
        # if there is no route(6) key in the dictionary we can immediately
        # bail out early
        if route not in static:
            continue

        # When leaking routes to other VRFs we must ensure that the destination
        # VRF exists
        for prefix, prefix_options in static[route].items():
            # both the interface and next-hop CLI node can have a VRF subnode,
            # thus we check this using a for loop
            for type in ['interface', 'next_hop']:
                if type in prefix_options:
                    for interface, interface_config in prefix_options[type].items():
                        verify_vrf(interface_config)

    # FRR staticd refuses a blackhole or reject route and a next-hop or
    # interface route for the same prefix with the same distance, which only
    # shows up when frr-reload fails after the commit. Routes in a table are
    # checked as well, blackhole and reject at once is refused there too. The
    # default routes of DHCP and PPPoE interfaces change without a commit of
    # this node, FRRender drops a blackhole or reject route next to them.
    def route_distance(base, route, prefix, node, config, name=None):
        # Compare the numbers, the validator accepts leading zeros
        if 'distance' in config:
            return int(config['distance'])
        # the default distance comes from the CLI definition, a tag node needs
        # a value in the path
        path = base + [route, prefix, node]
        if name:
            path.append(name)
        return int(default_value(path + ['distance']))

    # the CLI path of the routes, a table or a VRF changes it
    static_base = ['protocols', 'static']
    if vrf:
        static_base = ['vrf', 'name', vrf] + static_base
    sources = [(static_base, static)]
    for table, table_config in static.get('table', {}).items():
        sources.append((static_base + ['table', table], table_config))

    for base, source in sources:
        for route in ['route', 'route6']:
            for prefix, prefix_options in source.get(route, {}).items():
                # a disabled route is not rendered, so it does not conflict
                if all(
                    discard in prefix_options
                    and 'disable' not in prefix_options[discard]
                    for discard in ['blackhole', 'reject']
                ):
                    raise ConfigError(
                        f'Cannot use both blackhole and reject for '
                        f'prefix "{prefix}"!'
                    )

                for discard in ['blackhole', 'reject']:
                    if discard not in prefix_options:
                        continue
                    if 'disable' in prefix_options[discard]:
                        continue
                    discard_distance = route_distance(
                        base, route, prefix, discard, prefix_options[discard]
                    )
                    for type in ['interface', 'next_hop']:
                        node = type.replace('_', '-')
                        for name, config in prefix_options.get(type, {}).items():
                            if 'disable' in config:
                                continue
                            if (
                                route_distance(base, route, prefix, node, config, name)
                                == discard_distance
                            ):
                                raise ConfigError(
                                    f'Cannot use {discard} and {node} "{name}" '
                                    f'with the same distance {discard_distance} '
                                    f'for prefix "{prefix}"!'
                                )

                    # A dhcp-interface route has no distance option, it is
                    # rendered like a next-hop route without a distance as soon
                    # as the interface has a gateway
                    if discard_distance == route_distance(
                        base, route, prefix, 'next-hop', {}, 'dhcp'
                    ):
                        for name in prefix_options.get('dhcp_interface', []):
                            raise ConfigError(
                                f'Cannot use {discard} and dhcp-interface "{name}" '
                                f'with the same distance {discard_distance} for '
                                f'prefix "{prefix}"!'
                            )

    if 'multicast' in static and 'route' in static['multicast']:
        for prefix, prefix_options in static['multicast']['route'].items():
            if not IPv4Network(prefix).is_multicast:
                raise ConfigError(f'{prefix} is not a multicast network!')

    # VPP resources this change takes (runtime headroom check)
    if config_dict.get('vpp_resource_check'):
        config_dict['vpp_resource_check'].verify()

    return None

def generate(config_dict):
    if not has_frr_protocol_in_dict(config_dict, 'static'):
        return None

    vrf = None
    if 'vrf_context' in config_dict:
        vrf = config_dict['vrf_context']

    # equivalent of the C foo ? 'a' : 'b' statement
    static = vrf and dict_search(f'vrf.name.{vrf}.protocols.static',
                                 config_dict) or config_dict['static']

    # Collect interfaces that have DHCP configuration for DHCP hooks. This must
    # be derived from the entire config_dict and not from the (possibly
    # VRF-narrowed) static dict above, as DHCP_HOOK_IFLIST is a single global
    # file - a per VRF invocation would otherwise clobber the list.
    dhcp_interfaces = get_dhcp_route_interfaces(config_dict)

    # Write the interface list for DHCP hooks or clean up if empty
    if dhcp_interfaces:
        write_file(DHCP_HOOK_IFLIST, " ".join(dhcp_interfaces))
    elif os.path.exists(DHCP_HOOK_IFLIST):
        os.unlink(DHCP_HOOK_IFLIST)

    # Put routing table names in /etc/iproute2/rt_tables
    render(config_file, 'iproute2/static.conf.j2', static)

    return None

def apply(config_dict):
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
