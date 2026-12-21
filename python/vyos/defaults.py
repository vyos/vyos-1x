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

import os

base_dir = '/usr/libexec/vyos'

directories = {
  'base' : f'{base_dir}',
  'data' : '/usr/share/vyos/',
  'conf_mode' : f'{base_dir}/conf_mode',
  'op_mode' : f'{base_dir}/op_mode',
  'services' : f'{base_dir}/services',
  'config' : '/opt/vyatta/etc/config',
  'migrate' : '/opt/vyatta/etc/config-migrate/migrate',
  'activate' : f'{base_dir}/activate',
  'log' : '/var/log/vyatta',
  'templates' : '/usr/share/vyos/templates/',
  'certbot' : '/config/auth/letsencrypt',
  'api_schema': f'{base_dir}/services/api/graphql/graphql/schema/',
  'api_client_op': f'{base_dir}/services/api/graphql/graphql/client_op/',
  'api_templates': f'{base_dir}/services/api/graphql/session/templates/',
  'isc_dhclient_dir' : '/run/dhclient',
  'dhcp6_client_dir' : '/run/dhcp6c',
  'vyos_configdir' : '/opt/vyatta/config',
  'completion_dir' : f'{base_dir}/completion',
  'ca_certificates' : '/usr/local/share/ca-certificates/vyos',
  'podman_storage' : '/usr/lib/live/mount/persistence/container/storage',
  'ppp_nexthop_dir' : '/run/ppp_nexthop',
  'proto_path' : '/usr/share/vyos/vyconf',
  'vyconf_session_dir' : f'{base_dir}/vyconf/session'
}

systemd_services = {
    'haproxy' : 'haproxy.service',
    'openconnect': 'ocserv.service',
    'syslog' : 'syslog.service',
    'snmpd' : 'snmpd.service',
    'kdump': 'kdump-tools.service',
}

internal_ports = {
    'certbot_haproxy' : 65080, # Certbot running behind haproxy
}

config_files = {
    'sshd_user_ca' : '/run/sshd/trusted_user_ca',
    'igmp_proxy' : '/run/igmpproxy/igmpproxy.conf',
}

config_status = '/tmp/vyos-config-status'
config_boot_error = '/run/vyos-config-boot-error'
api_config_state = '/run/http-api-state'
api_ready_state = '/run/http-api-ready'
frr_debug_enable = '/tmp/vyos.frr.debug'
dhclient_debug_enable = '/tmp/vyos.dhclient.debug'
static_route_dhcp_interfaces_path = '/tmp/static_dhcp_interfaces'
vyos_configd_socket_path = 'ipc:///run/vyos-configd.sock'
podman_mount_program = '/usr/bin/fuse-overlayfs'
vyos_domain_resolver_condition_path = '/run/use-vyos-domain-resolver'

cfg_group = 'vyattacfg'

cfg_vintage = 'vyos'

commit_lock = os.path.join(directories['vyos_configdir'], '.lock')

component_version_json = os.path.join(directories['data'], 'component-versions.json')

config_default = os.path.join(directories['data'], 'config.boot.default')

rt_symbolic_names = {
  # Standard routing tables for Linux & reserved IDs for VyOS
  'default': 253, # Confusingly, a final fallthru, not the default.
  'main': 254,    # The actual global table used by iproute2 unless told otherwise.
  'local': 255,   # Special kernel loopback table.
}

rt_global_vrf = rt_symbolic_names['main']
rt_global_table = rt_symbolic_names['main']

# Firewall marks fragments with bit 31 of the packet mark until the filter
# hooks are done. Firewall and routing policy marks stop at 2147483647, so the
# bit is free - anything matching a mark while the bit can be set must mask it.
fragment_mark_bit = '0x80000000'
user_mark_mask = '0x7fffffff'

# Loads nft rules with an hour match again whenever the UTC offset changes
nft_time_refresh = f'{base_dir}/vyos-nft-time-refresh.py'

vyconfd_conf = '/etc/vyos/vyconfd.conf'

DEFAULT_COMMIT_CONFIRM_MINUTES = 10

commit_hooks = {'pre': '/etc/commit/pre-hooks.d',
                'post': '/etc/commit/post-hooks.d'
               }

airbag_noteworthy_size = 20

SSH_DSA_DEPRECATION_WARNING: str = \
'Support for SSH-DSA keys is deprecated and will be removed in VyOS 1.6. ' \
'Please update affected keys to a supported algorithm (e.g., RSA, ECDSA or ' \
'ED25519) to avoid authentication failures after the upgrade.'

reference_tree_cache = '/usr/share/vyos/reftree.cache'

activation_list = os.path.join(directories['config'], 'activation-list')
activation_init = os.path.join(directories['data'], 'activation-init')
activation_hint = os.path.join(directories['data'], '.activation_hint')

config_sync_exclusion_list = os.path.join(
    directories['data'], 'config-sync-exclude.json'
)

# IP rule priority for WireGuard fwmark-based VRF routing rules.
# Sits between the l3mdev rule (1000) and the l3mdev unreachable rule (2000),
# ensuring fwmark-tagged tunnel packets are routed into the correct VRF table.
wireguard_fwmark_pref = '1998'

# Tiered auto-sizing based on total system RAM, determined by
# empirical testing across representative VyOS deployments:
#   1G  -  8G RAM  ->  reserve 512M
#   8G  - 64G RAM  ->  reserve 768M
#   64G+      RAM  ->  reserve 1G
KDUMP_DEFAULT_MEMORY_AUTO = '1G-8G:512M,8G-64G:768M,64G-:1G'

vpp_failure_handler_marker = '/run/vpp-failure-handler'

# PID of the process reverting an unconfirmed 'commit-confirm' (soft revert)
commit_confirm_revert_marker = '/run/vyos-commit-confirm-revert'
