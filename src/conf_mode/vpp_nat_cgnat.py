# Copyright (C) VyOS Inc.
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License along
# with this program; if not, write to the Free Software Foundation, Inc.,
# 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301 USA.

from vyos import ConfigError
from vyos.vpp.config_resource_checks.capacity import ResourceCheck
from vyos.config import Config, config_dict_merge
from vyos.configdict import node_changed
from vyos.configdiff import Diff
from vyos.vpp.utils import cli_ifaces_list
from vyos.vpp.utils import vpp_iface_name_transform

from vyos.vpp.nat.det44 import Det44
from vyos.vpp.control_vpp import VPPControl
from vyos.vpp.config_verify import verify_nat_interfaces
from vyos.vpp.config_verify import verify_vpp_interface_not_a_member

protocol_map = {
    'all': 0,
    'icmp': 1,
    'tcp': 6,
    'udp': 17,
}


def get_config(config=None) -> dict:
    if config:
        conf = config
    else:
        conf = Config()

    base = ['vpp', 'nat', 'cgnat']

    # Get config_dict with default values
    config = conf.get_config_dict(
        base,
        key_mangling=('-', '_'),
        get_first_key=True,
        no_tag_node_value_mangle=True,
    )

    if not conf.exists(['vpp']):
        config['remove_vpp'] = True
        return config

    # Get effective config as we need full dictionary to delete
    effective_config = conf.get_config_dict(
        base,
        key_mangling=('-', '_'),
        effective=True,
        get_first_key=True,
        no_tag_node_value_mangle=True,
    )

    if not config:
        config['remove'] = True

    # Get default values which we need to conditionally update into the
    # dictionary retrieved.
    default_values = conf.get_config_defaults(**config.kwargs, recursive=True)
    config = config_dict_merge(default_values, config)

    config_changed = node_changed(
        conf,
        base,
        key_mangling=('-', '_'),
        recursive=True,
        expand_nodes=Diff.DELETE | Diff.ADD,
    )

    changed_rules = node_changed(
        conf,
        base + ['rule'],
        key_mangling=('-', '_'),
        recursive=True,
        expand_nodes=Diff.DELETE | Diff.ADD,
    )

    changed_exclude_rules = node_changed(
        conf,
        base + ['exclude', 'rule'],
        key_mangling=('-', '_'),
        recursive=True,
        expand_nodes=Diff.DELETE | Diff.ADD,
    )

    if not config_changed:
        changed_rules = list(config.get('rule', {}).keys())
        changed_exclude_rules = list(config.get('exclude', {}).get('rule', {}).keys())

    config.update(
        {
            'changed_rules': changed_rules,
            'changed_exclude_rules': changed_exclude_rules,
            'vpp_ifaces': cli_ifaces_list(conf),
        }
    )

    config['nat44_config'] = conf.get_config_dict(
        ['vpp', 'nat', 'nat44'],
        key_mangling=('-', '_'),
        get_first_key=True,
        no_tag_node_value_mangle=True,
    )

    if effective_config:
        config.update({'effective': effective_config})

    # VPP interface membership data for member-conflict checks
    config['interfaces_vpp'] = conf.get_config_dict(
        ['interfaces', 'vpp'],
        key_mangling=('-', '_'),
        get_first_key=True,
        no_tag_node_value_mangle=True,
    )

    # VPP resources this change takes without restarting VPP
    config['vpp_resource_check'] = ResourceCheck.for_runtime(conf)

    return config


def verify(config):
    if 'remove' in config or 'remove_vpp' in config:
        return None

    if 'interface' not in config:
        raise ConfigError('Interfaces must be configured for CGNAT')
    if 'rule' not in config:
        raise ConfigError('Rules must be configured for CGNAT')

    required_keys = {'inside', 'outside'}
    missing_keys = required_keys - set(config['interface'].keys())
    if missing_keys:
        raise ConfigError(
            f'Both inside and outside interfaces must be configured. '
            f'Please add: {", ".join(missing_keys)}'
        )

    conflict_ifaces = set(config['interface']['inside']).intersection(
        set(config['interface']['outside'])
    )
    if conflict_ifaces:
        raise ConfigError(
            f'Interface cannot be both inside and outside. '
            f'Please choose a side for: {", ".join(conflict_ifaces)} '
        )

    verify_nat_interfaces(config, 'nat44')

    vpp = VPPControl()
    for direction in ['inside', 'outside']:
        for interface in config['interface'][direction]:
            vpp_iface_name = vpp_iface_name_transform(interface)
            if vpp.get_sw_if_index(vpp_iface_name) is None:
                raise ConfigError(
                    f'{interface} must be a VPP interface for {direction} CGNAT interface'
                )
            verify_vpp_interface_not_a_member(interface, config)

    required_keys = {'outside_prefix', 'inside_prefix'}
    for rule in config['rule']:
        missing_keys = required_keys - set(config['rule'][rule].keys())
        if missing_keys:
            raise ConfigError(
                f'Both inside-prefix and outside-prefix must be configured in rule {rule}. '
                f'Please add: {", ".join(missing_keys).replace("_", "-")}'
            )

    # Verify exclude rules (identity mappings)
    if 'exclude' in config:
        # Track identity mappings to detect duplicates
        seen_mappings = {}

        for rule, rule_config in config['exclude'].get('rule', {}).items():
            error_msg = f'Exclude rule {rule}:'

            if 'local_address' not in rule_config:
                raise ConfigError(f'{error_msg} local-address must be specified')

            has_protocol = (
                'protocol' in rule_config and rule_config.get('protocol') != 'all'
            )
            has_port = 'local_port' in rule_config

            # Either both protocol and local-port are set, or neither
            if has_protocol != has_port:
                raise ConfigError(
                    f'{error_msg} protocol and local-port must either both be specified or both omitted'
                )

            # Check for duplicate identity mappings
            # VPP identifies identity mappings by (address, protocol, port) tuple
            local_addr = rule_config['local_address']
            protocol = rule_config.get('protocol', 'all')
            port = rule_config.get('local_port', 0)

            mapping_key = (local_addr, protocol, port)

            if mapping_key in seen_mappings:
                duplicate_rule = seen_mappings[mapping_key]
                raise ConfigError(
                    f'{error_msg} duplicate identity mapping - '
                    f'address {local_addr}, protocol {protocol}, port {port} '
                    f'already configured in exclude rule {duplicate_rule}'
                )

            seen_mappings[mapping_key] = rule

    # VPP resources this change takes (runtime headroom check)
    if config.get('vpp_resource_check'):
        config['vpp_resource_check'].verify()


def generate(config):
    pass


def apply(config):
    if 'remove_vpp' in config:
        return None

    cgnat = Det44()

    if 'remove' in config:
        cgnat.disable_det44_plugin()
        return None

    restore_routes = False
    if 'effective' in config:
        remove_config = config.get('effective')
        # Delete only interfaces removed from the configuration
        effective_ifaces = remove_config.get('interface', {})
        for interface in effective_ifaces.get('inside', []):
            if interface not in config['interface']['inside']:
                vpp_iface_name = vpp_iface_name_transform(interface)
                cgnat.delete_det44_interface_inside(vpp_iface_name)
        for interface in effective_ifaces.get('outside', []):
            if interface not in config['interface']['outside']:
                vpp_iface_name = vpp_iface_name_transform(interface)
                cgnat.delete_det44_interface_outside(vpp_iface_name)
                restore_routes = True
        # Delete CGNAT rules
        unchanged_pools = [
            rule_config['outside_prefix']
            for rule, rule_config in config['rule'].items()
            if rule not in config['changed_rules']
        ]
        for rule in config['changed_rules']:
            if rule in remove_config.get('rule', {}):
                rule_config = remove_config['rule'][rule]
                in_addr, in_plen = rule_config['inside_prefix'].split('/')
                out_addr, out_plen = rule_config['outside_prefix'].split('/')
                cgnat.delete_det44_mapping(
                    in_addr=in_addr,
                    in_plen=int(in_plen),
                    out_addr=out_addr,
                    out_plen=int(out_plen),
                )
                if rule_config['outside_prefix'] in unchanged_pools:
                    restore_routes = True
        # Delete CGNAT exclude rules
        for rule in config['changed_exclude_rules']:
            if rule in remove_config.get('exclude', {}).get('rule', {}):
                rule_config = remove_config['exclude']['rule'][rule]
                cgnat.delete_det44_identity_mapping(
                    ip_address=rule_config.get('local_address'),
                    protocol=protocol_map[rule_config.get('protocol', 'all')],
                    port=int(rule_config.get('local_port', 0)),
                    tag=rule_config.get('description', ''),
                )

    # Add DET44
    cgnat.enable_det44_plugin()
    # Add configured interfaces that VPP does not list, e.g. after VPP or
    # the interface was re-created. VPP refuses an interface it lists in the
    # other direction, so remove that entry first
    det44_inside = cgnat.get_det44_interfaces_inside()
    det44_outside = cgnat.get_det44_interfaces_outside()
    for interface in config['interface']['inside']:
        vpp_iface_name = vpp_iface_name_transform(interface)
        sw_if_index = cgnat.vpp.get_sw_if_index(vpp_iface_name)
        if sw_if_index in det44_outside:
            cgnat.delete_det44_interface_outside(vpp_iface_name)
            restore_routes = True
        if sw_if_index not in det44_inside:
            cgnat.add_det44_interface_inside(vpp_iface_name)
    for interface in config['interface']['outside']:
        vpp_iface_name = vpp_iface_name_transform(interface)
        sw_if_index = cgnat.vpp.get_sw_if_index(vpp_iface_name)
        if sw_if_index in det44_inside:
            cgnat.delete_det44_interface_inside(vpp_iface_name)
        # Workaround until fixed in VPP: DET44 removes the pool routes with any
        # outside interface or rule, even if the remaining ones still need them.
        # Re-add outside interfaces to restore the routes
        if sw_if_index in det44_outside:
            if not restore_routes:
                continue
            cgnat.delete_det44_interface_outside(vpp_iface_name)
        cgnat.add_det44_interface_outside(vpp_iface_name)
    # Add CGNAT rules
    for rule in config['changed_rules']:
        if rule in config.get('rule', {}):
            rule_config = config['rule'][rule]
            in_addr, in_plen = rule_config['inside_prefix'].split('/')
            out_addr, out_plen = rule_config['outside_prefix'].split('/')
            cgnat.add_det44_mapping(
                in_addr=in_addr,
                in_plen=int(in_plen),
                out_addr=out_addr,
                out_plen=int(out_plen),
            )
    # Add CGNAT exclude rules
    for rule in config['changed_exclude_rules']:
        if rule in config.get('exclude', {}).get('rule', {}):
            rule_config = config['exclude']['rule'][rule]
            cgnat.add_det44_identity_mapping(
                ip_address=rule_config.get('local_address'),
                protocol=protocol_map[rule_config.get('protocol', 'all')],
                port=int(rule_config.get('local_port', 0)),
                tag=rule_config.get('description', ''),
            )
    # Set CGNAT timeouts
    cgnat.set_det44_timeouts(
        icmp=int(config['timeout']['icmp']),
        udp=int(config['timeout']['udp']),
        tcp_established=int(config['timeout']['tcp_established']),
        tcp_transitory=int(config['timeout']['tcp_transitory']),
    )


if __name__ == '__main__':
    try:
        c = get_config()
        verify(c)
        generate(c)
        apply(c)
    except ConfigError as e:
        print(e)
        exit(1)
