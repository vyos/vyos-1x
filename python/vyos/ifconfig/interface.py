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
import re
import json

from copy import deepcopy
from glob import glob

from ipaddress import IPv4Network
from ipaddress import IPv6Interface
from netifaces import ifaddresses # pylint: disable = no-name-in-module
from socket import AF_INET
from socket import AF_INET6

from vyos.base import Warning
from vyos.configdict import list_diff
from vyos.configdict import dict_merge
from vyos.configdict import get_vlan_ids
from vyos.defaults import directories
from vyos.ifconfig.ifname_store import permanent_mac
from vyos.ifconfig.ifname_store import recorded_mac
from vyos.template import is_ipv4
from vyos.template import is_ipv6
from vyos.template import render
from vyos.utils.network import mac2eui64
from vyos.utils.dict import dict_search
from vyos.utils.network import get_interface_config
from vyos.utils.network import get_interface_address
from vyos.utils.network import get_interface_namespace
from vyos.utils.network import get_vrf_tableid
from vyos.utils.network import interface_exists
from vyos.utils.network import is_netns_interface
from vyos.utils.process import is_systemd_service_active
from vyos.utils.process import is_systemd_unit_live
from vyos.utils.process import process_named_running
from vyos.utils.process import stop_systemd_unit
from vyos.utils.process import run
from vyos.utils.process import cmdl
from vyos.utils.process import rc_cmd
from vyos.utils.file import read_file
from vyos.utils.file import write_file
from vyos.utils.network import is_intf_addr_assigned
from vyos.utils.network import is_ipv6_link_local
from vyos.utils.assertion import assert_boolean
from vyos.utils.assertion import assert_list
from vyos.utils.assertion import assert_mac
from vyos.utils.assertion import assert_mtu
from vyos.utils.assertion import assert_positive
from vyos.utils.assertion import assert_range
from vyos.ifconfig.control import Control
from vyos.ifconfig.vrrp import VRRP
from vyos.ifconfig.operational import Operational
from vyos.ifconfig import Section
from vyos import ConfigError

link_local_prefix = 'fe80::/64'


def _mask_to_prefixlen(mask: str):
    try:
        from ipaddress import IPv4Network

        return IPv4Network(f'0.0.0.0/{mask}').prefixlen
    except ValueError:
        return None


def _isc_expire_epoch(value: str):
    """Unix time of an ISC `expire` value. None means it does not expire.

    Forms dhclient writes: `never`, `epoch <seconds>`, and
    `<wday> YYYY/MM/DD HH:MM:SS` (UTC). Unparseable values are None so the
    caller keeps the lease.
    """
    parts = value.split()
    if not parts or parts[0] == 'never':
        return None
    if parts[0] == 'epoch' and len(parts) >= 2:
        try:
            return int(parts[1])
        except ValueError:
            return None
    if len(parts) >= 3:
        import calendar
        import time

        stamp = f'{parts[-2]} {parts[-1]}'
        try:
            return int(calendar.timegm(time.strptime(stamp, '%Y/%m/%d %H:%M:%S')))
        except ValueError:
            return None
    return None


def _lease_usable(info: dict) -> bool:
    """True when the record has an address that is not past `expire`."""
    if not info.get('addr'):
        return False
    expire = info.get('expire')
    if expire is None:
        return True
    import time

    return expire > int(time.time())


def _isc_lease_info(path: str) -> dict:
    """Lease addr/prefix/router/server from ISC `lease { }` or script env dump.

    `expire` is a unix time when the record carries one. ISC `expire never`
    and a missing timestamp leave it unset.
    """
    info: dict = {}
    try:
        with open(path) as f:
            text = f.read()
    except OSError:
        return info
    if 'lease {' in text:
        body = text.split('lease {')[-1]
        for line in body.splitlines():
            line = line.strip().rstrip(';')
            if line.startswith('fixed-address '):
                info['addr'] = line.split()[1]
            elif line.startswith('option subnet-mask '):
                pfx = _mask_to_prefixlen(line.split()[2])
                if pfx is not None:
                    info['prefixlen'] = pfx
            elif line.startswith('option routers '):
                info['router'] = line.split()[2].split(',')[0]
            elif line.startswith('option dhcp-server-identifier '):
                info['server'] = line.split()[2]
            elif line.startswith('expire '):
                expire = _isc_expire_epoch(line[len('expire ') :])
                if expire is not None:
                    info['expire'] = expire
        return info
    # VyOS dhclient-script env dump (reason='BOUND', new_ip_address=...)
    kv = {}
    for line in text.splitlines():
        if '=' not in line:
            continue
        k, v = line.split('=', 1)
        kv[k.strip()] = v.strip().strip('\'"')
    if kv.get('new_ip_address'):
        info['addr'] = kv['new_ip_address']
    if kv.get('new_subnet_mask'):
        pfx = _mask_to_prefixlen(kv['new_subnet_mask'])
        if pfx is not None:
            info['prefixlen'] = pfx
    if kv.get('new_routers'):
        info['router'] = kv['new_routers'].split()[0]
    if kv.get('new_dhcp_server_identifier'):
        info['server'] = kv['new_dhcp_server_identifier']
    raw_expiry = kv.get('new_expiry')
    if raw_expiry:
        try:
            info['expire'] = int(raw_expiry)
        except ValueError:
            pass
    return info


def _write_temp_isc_lease(path: str, info: dict, interface: str) -> None:
    addr = info.get('addr')
    if not addr:
        raise ValueError('no lease address')
    lines = ['lease {', f'  interface "{interface}";', f'  fixed-address {addr};']
    pfx = info.get('prefixlen')
    if pfx is not None:
        from ipaddress import IPv4Network

        mask = str(IPv4Network(f'0.0.0.0/{pfx}').netmask)
        lines.append(f'  option subnet-mask {mask};')
    if info.get('router'):
        lines.append(f'  option routers {info["router"]};')
    if info.get('server'):
        lines.append(f'  option dhcp-server-identifier {info["server"]};')
    lines.append('}')
    with open(path, 'w') as f:
        f.write('\n'.join(lines) + '\n')


def _iface_admin_up(ifname, netns=None) -> bool:
    code, out = rc_cmd(['ip', '-j', 'link', 'show', 'dev', ifname], netns=netns)
    if code != 0 or not out:
        return False
    try:
        data = json.loads(out)
        return 'UP' in data[0].get('flags', [])
    except (json.JSONDecodeError, IndexError, TypeError, KeyError):
        return False


def _dhcp_if_metric(ifname, config=None):
    """IF_METRIC for dhclient -r. Op-mode Interface() has no config dict."""
    if config:
        metric = dict_search('dhcp_options.default_route_distance', config)
        if metric:
            return str(metric)
    override = f'/run/systemd/system/dhclient@{ifname}.service.d/10-override.conf'
    try:
        with open(override) as f:
            text = f.read()
    except OSError:
        return None
    match = re.search(r'IF_METRIC=(\d+)', text)
    return match.group(1) if match else None


def _wait_dhcp_neigh(ifname, target, vrf=None, netns=None, timeout=5.0) -> bool:
    """Nudge ARP/ND and wait until the neigh is usable.

    Do not wait for ICMP success: a dropped echo still costs ping -W, and
    RELEASE only needs L2. Background ping is the probe; we poll neigh.
    """
    import time
    from subprocess import DEVNULL
    from subprocess import Popen
    from vyos.utils.process import get_wrapper

    cmd = get_wrapper(vrf, netns) + [
        'ping',
        '-c',
        '1',
        '-W',
        '1',
        '-I',
        ifname,
        target,
    ]
    probe = Popen(cmd, stdout=DEVNULL, stderr=DEVNULL, start_new_session=True)
    usable = ('REACHABLE', 'STALE', 'DELAY', 'PROBE', 'PERMANENT')
    start = time.monotonic()
    deadline = start + timeout
    arp_in_flight = False
    try:
        while time.monotonic() < deadline:
            code, out = rc_cmd(
                ['ip', '-j', 'neigh', 'show', 'to', target, 'dev', ifname],
                netns=netns,
            )
            if code == 0 and out:
                try:
                    rows = json.loads(out)
                except json.JSONDecodeError:
                    rows = []
                for row in rows:
                    states = row.get('state') or []
                    if any(state in usable for state in states):
                        return True
                    if states:
                        arp_in_flight = True
            # No ARP on this iface (nexthop resolved elsewhere): do not
            # stall the full timeout. INCOMPLETE/FAILED keeps waiting.
            if not arp_in_flight and (time.monotonic() - start) >= 1.0:
                return False
            time.sleep(0.2)
        return False
    finally:
        try:
            os.killpg(probe.pid, 9)
        except OSError:
            try:
                probe.kill()
            except OSError:
                pass


def _dhclient_release_run(argv, vrf=None, netns=None, timeout=8) -> None:
    """Run dhclient -r. On hang, kill the process group so dhclient-script
    cannot flush an address a replacement client has already bound."""
    from subprocess import PIPE
    from subprocess import Popen
    from subprocess import TimeoutExpired
    from vyos.utils.process import get_wrapper

    cmd = get_wrapper(vrf, netns) + list(argv)
    proc = Popen(cmd, stdout=PIPE, stderr=PIPE, start_new_session=True)
    try:
        proc.communicate(timeout=timeout)
    except TimeoutExpired:
        try:
            os.killpg(proc.pid, 9)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.communicate(timeout=1)
        except Exception:
            pass


def _jmes_search(expression, data):
    """jmespath.search with a deferred import.

    The lookups below live in lambdas evaluated at call time, so importing
    jmespath at module scope would put it on the vyos.ifconfig import path for
    no reason.
    """
    import jmespath

    return jmespath.search(expression, data)


def _number(value: str) -> int:
    """A number the way iproute2 reads it, a leading zero means octal"""
    return int(value, 8) if len(value) > 1 and value[0] == '0' else int(value)


def _qos_pairs(mapping: str, ingress: bool) -> set[tuple[int, int]] | None:
    """from:to pairs of a QoS mapping as the kernel lists them: numbers like
    iproute2 reads them ('010' is 8, '01' is 1), the VLAN priority (3 bits) is
    the source of an ingress and the target of an egress mapping, the last pair
    of a source wins, a pair that maps to 0 is left out. None for a mapping
    that is not valid"""
    pairs = {}
    for item in mapping.split():
        src, _, dst = item.partition(':')
        if not (src.isdigit() and dst.isdigit()):
            return None
        src, dst = _number(src), _number(dst)
        if ingress:
            src &= 7
        else:
            dst &= 7
        pairs[src] = dst
    return {(src, dst) for src, dst in pairs.items() if dst}


def vlan_qos_changed(vif_ifname: str, vif_config: dict) -> bool:
    """The QoS mappings of the VLAN interface in the kernel differ from the
    configuration, the update creates the VLAN interface again then. The
    mappings are only set when the VLAN interface is created, a mapping that
    is added or removed in the configuration needs a new VLAN interface"""
    cur_cfg = get_interface_config(vif_ifname)
    for qos in ['ingress_qos', 'egress_qos']:
        listed = dict_search(f'linkinfo.info_data.{qos}', cur_cfg) or []
        kernel = {(item['from'], item['to']) for item in listed}
        if kernel != _qos_pairs(vif_config.get(qos, ''), qos == 'ingress_qos'):
            return True
    return False


class Interface(Control):
    # This is the class which will be used to create
    # self.operational, it allows subclasses, such as
    # WireGuard to modify their display behaviour
    OperationalClass = Operational

    rpf_sets = ['rpfilter_strict_ifaces', 'rpfilter_loose_ifaces', 'rpfilter_strict']

    options = ['debug', 'create']
    default = {
        'debug': True,
        'create': True,
    }
    definition = {
        'section': '',
        'prefixes': [],
        'vlan': False,
        'bondable': False,
        'broadcast': False,
        'bridgeable':  False,
        'eternal': '',
    }

    # T9060: Interfaces negotiating their IPv6 interface identifier with the
    # remote end - PPP links via IPV6CP (RFC 5072) - must not receive an
    # additional EUI-64 derived link-local address unknown to the peer.
    _ipv6_default_link_local = True

    _command_get = {
        'admin_state': {
            'shellcmd': 'ip -json link show dev {ifname}',
            'format': lambda j: 'up' if 'UP' in _jmes_search('[*].flags | [0]', json.loads(j)) else 'down',
        },
        'alias': {
            'shellcmd': 'ip -json -detail link list dev {ifname}',
            'format': lambda j: _jmes_search('[*].ifalias | [0]', json.loads(j)) or '',
        },
        'ifindex': {
            'shellcmd': 'ip -json -detail link list dev {ifname}',
            'format': lambda j: _jmes_search('[*].ifindex | [0]', json.loads(j)) or '',
        },
        'mac': {
            'shellcmd': 'ip -json -detail link list dev {ifname}',
            'format': lambda j: _jmes_search('[*].address | [0]', json.loads(j)),
        },
        'min_mtu': {
            'shellcmd': 'ip -json -detail link list dev {ifname}',
            'format': lambda j: _jmes_search('[*].min_mtu | [0]', json.loads(j)),
        },
        'max_mtu': {
            'shellcmd': 'ip -json -detail link list dev {ifname}',
            'format': lambda j: _jmes_search('[*].max_mtu | [0]', json.loads(j)),
        },
        'mtu': {
            'shellcmd': 'ip -json -detail link list dev {ifname}',
            'format': lambda j: _jmes_search('[*].mtu | [0]', json.loads(j)),
        },
        'oper_state': {
            'shellcmd': 'ip -json -detail link list dev {ifname}',
            'format': lambda j: _jmes_search('[*].operstate | [0]', json.loads(j)),
        },
        'vrf': {
            'shellcmd': 'ip -json -detail link list dev {ifname}',
            'format': lambda j: _jmes_search('[?linkinfo.info_slave_kind == `vrf`].master | [0]', json.loads(j)),
        },
    }

    _command_set = {
        'admin_state': {
            'validate': lambda v: assert_list(v, ['up', 'down']),
            'shellcmd': 'ip link set dev {ifname} {value}',
        },
        'alias': {
            'convert': lambda name: name if name else '',
            'shellcmd': 'ip link set dev {ifname} alias "{value}"',
        },
        'bridge_port_isolation': {
            'validate': lambda v: assert_list(v, ['on', 'off']),
            'shellcmd': 'bridge link set dev {ifname} isolated {value}',
        },
        'mac': {
            'validate': assert_mac,
            'shellcmd': 'ip link set dev {ifname} address {value}',
        },
        'mtu': {
            'validate': assert_mtu,
            'shellcmd': 'ip link set dev {ifname} mtu {value}',
        },
        'vrf': {
            'convert': lambda v: f'master {v}' if v else 'nomaster',
            'shellcmd': 'ip link set dev {ifname} {value}',
        },
    }

    _sysfs_set = {
        'arp_cache_tmo': {
            'location': '/proc/sys/net/ipv4/neigh/{ifname}/base_reachable_time_ms',
        },
        'arp_filter': {
            'validate': assert_boolean,
            'location': '/proc/sys/net/ipv4/conf/{ifname}/arp_filter',
        },
        'arp_accept': {
            'validate': lambda arp: assert_range(arp,0,2),
            'location': '/proc/sys/net/ipv4/conf/{ifname}/arp_accept',
        },
        'arp_announce': {
            'validate': assert_boolean,
            'location': '/proc/sys/net/ipv4/conf/{ifname}/arp_announce',
        },
        'arp_ignore': {
            'validate': assert_boolean,
            'location': '/proc/sys/net/ipv4/conf/{ifname}/arp_ignore',
        },
        'ipv4_forwarding': {
            'validate': assert_boolean,
            'location': '/proc/sys/net/ipv4/conf/{ifname}/forwarding',
        },
        'ipv4_directed_broadcast': {
            'validate': assert_boolean,
            'location': '/proc/sys/net/ipv4/conf/{ifname}/bc_forwarding',
        },
        'ipv6_accept_ra': {
            'validate': lambda ara: assert_range(ara,0,3),
            'location': '/proc/sys/net/ipv6/conf/{ifname}/accept_ra',
        },
        'ipv6_autoconf': {
            'validate': lambda aco: assert_range(aco,0,2),
            'location': '/proc/sys/net/ipv6/conf/{ifname}/autoconf',
        },
        'ipv6_forwarding': {
            'validate': lambda fwd: assert_range(fwd,0,2),
            'location': '/proc/sys/net/ipv6/conf/{ifname}/forwarding',
        },
        'ipv6_accept_dad': {
            'validate': lambda dad: assert_range(dad,0,3),
            'location': '/proc/sys/net/ipv6/conf/{ifname}/accept_dad',
        },
        'ipv6_dad_transmits': {
            'validate': assert_positive,
            'location': '/proc/sys/net/ipv6/conf/{ifname}/dad_transmits',
        },
        'ipv6_cache_tmo': {
            'location': '/proc/sys/net/ipv6/neigh/{ifname}/base_reachable_time_ms',
        },
        'path_cost': {
            # XXX: we should set a maximum
            'validate': assert_positive,
            'location': '/sys/class/net/{ifname}/brport/path_cost',
            'errormsg': '{ifname} is not a bridge port member'
        },
        'path_priority': {
            # XXX: we should set a maximum
            'validate': assert_positive,
            'location': '/sys/class/net/{ifname}/brport/priority',
            'errormsg': '{ifname} is not a bridge port member'
        },
        'bpdu_guard': {
            'validate': assert_boolean,
            'location': '/sys/class/net/{ifname}/brport/bpdu_guard',
            'errormsg': '{ifname} is not a bridge port member'
        },
        'root_guard': {
            'validate': assert_boolean,
            'location': '/sys/class/net/{ifname}/brport/root_block',
            'errormsg': '{ifname} is not a bridge port member'
        },
        'learning': {
            'validate':  assert_boolean,
            'location': '/sys/class/net/{ifname}/brport/learning',
            'errormsg': '{ifname} is not a bridge port member'
        },
        'proxy_arp': {
            'validate': assert_boolean,
            'location': '/proc/sys/net/ipv4/conf/{ifname}/proxy_arp',
        },
        'proxy_arp_pvlan': {
            'validate': assert_boolean,
            'location': '/proc/sys/net/ipv4/conf/{ifname}/proxy_arp_pvlan',
        },
        # link_detect vs link_filter name weirdness
        'link_detect': {
            'validate': lambda link: assert_range(link,0,3),
            'location': '/proc/sys/net/ipv4/conf/{ifname}/link_filter',
        },
        'per_client_thread': {
            'validate': assert_boolean,
            'location': '/sys/class/net/{ifname}/threaded',
        },
    }

    _sysfs_get = {
        'arp_cache_tmo': {
            'location': '/proc/sys/net/ipv4/neigh/{ifname}/base_reachable_time_ms',
        },
        'arp_filter': {
            'location': '/proc/sys/net/ipv4/conf/{ifname}/arp_filter',
        },
        'arp_accept': {
            'location': '/proc/sys/net/ipv4/conf/{ifname}/arp_accept',
        },
        'arp_announce': {
            'location': '/proc/sys/net/ipv4/conf/{ifname}/arp_announce',
        },
        'arp_ignore': {
            'location': '/proc/sys/net/ipv4/conf/{ifname}/arp_ignore',
        },
        'ipv4_forwarding': {
            'location': '/proc/sys/net/ipv4/conf/{ifname}/forwarding',
        },
        'ipv4_directed_broadcast': {
            'location': '/proc/sys/net/ipv4/conf/{ifname}/bc_forwarding',
        },
        'ipv6_accept_ra': {
            'location': '/proc/sys/net/ipv6/conf/{ifname}/accept_ra',
        },
        'ipv6_autoconf': {
            'location': '/proc/sys/net/ipv6/conf/{ifname}/autoconf',
        },
        'ipv6_forwarding': {
            'location': '/proc/sys/net/ipv6/conf/{ifname}/forwarding',
        },
        'ipv6_accept_dad': {
            'location': '/proc/sys/net/ipv6/conf/{ifname}/accept_dad',
        },
        'ipv6_dad_transmits': {
            'location': '/proc/sys/net/ipv6/conf/{ifname}/dad_transmits',
        },
        'ipv6_cache_tmo': {
            'location': '/proc/sys/net/ipv6/neigh/{ifname}/base_reachable_time_ms',
        },
        'proxy_arp': {
            'location': '/proc/sys/net/ipv4/conf/{ifname}/proxy_arp',
        },
        'proxy_arp_pvlan': {
            'location': '/proc/sys/net/ipv4/conf/{ifname}/proxy_arp_pvlan',
        },
        'link_detect': {
            'location': '/proc/sys/net/ipv4/conf/{ifname}/link_filter',
        },
        'per_client_thread': {
            'validate': assert_boolean,
            'location': '/sys/class/net/{ifname}/threaded',
        },
    }

    @classmethod
    def exists(cls, ifname: str, netns: str=None) -> bool:
        cmd = f'ip link show dev {ifname}'
        if netns:
           cmd = f'ip netns exec {netns} {cmd}'
        return run(cmd) == 0

    @classmethod
    def get_config(cls):
        """
        Some but not all interfaces require a configuration when they are added
        using iproute2. This method will provide the configuration dictionary
        used by this class.
        """
        return deepcopy(cls.default)

    def __init__(self, ifname, **kargs):
        """
        This is the base interface class which supports basic IP/MAC address
        operations as well as DHCP(v6). Other interface which represent e.g.
        and ethernet bridge are implemented as derived classes adding all
        additional functionality.

        For creation you will need to provide the interface type, otherwise
        the existing interface is used

        DEBUG:
        This class has embedded debugging (print) which can be enabled by
        creating the following file:
        vyos@vyos# touch /tmp/vyos.ifconfig.debug

        Example:
        >>> from vyos.ifconfig import Interface
        >>> i = Interface('eth0')
        """
        self.config = deepcopy(kargs)
        self.config['ifname'] = self.ifname = ifname

        self._admin_state_down_cnt = 0

        # we must have updated config before initialising the Interface
        super().__init__(**kargs)

        if not self.exists(ifname):
            # Should an Instance of a child class (EthernetIf, DummyIf, ..)
            # be required, then create should be set to False to not accidentally create it.
            # In case a subclass does not define it, we use get to set the default to True
            if self.config.get('create', True):
                self._create()
            # If we cannot connect to the interface then let the caller know
            # as the class could not be correctly initialised
            else:
                raise Exception(f'interface "{ifname}" not found!')

        # temporary list of assigned IP addresses
        self._addr = []

        self.operational = self.OperationalClass(ifname)
        self.vrrp = VRRP(ifname)

    def _create(self, type: str=''):
        # Do not create interface that already exist or exists in netns
        netns = self.config.get('netns', None)
        if self.exists(f'{self.ifname}', netns=netns):
            return

        cmd = ['ip', 'link', 'add', 'dev', self.ifname]
        if type: cmd += ['type', type]
        self._cmdl(cmd)

    def remove(self, skip_delete=False):
        """
        Remove interface from operating system. Removing the interface
        deconfigures all assigned IP addresses and clear possible DHCP(v6)
        client processes.

        Example:
        >>> from vyos.ifconfig import Interface
        >>> i = Interface('eth0')
        >>> i.remove()
        """
        # T7813: VLAN sub-interfaces must be de-configured before this interface
        # is torn down, otherwise a running DHCP client can neither talk to the
        # server nor return its lease. Deleting an interface implicitly deletes
        # all its VLAN children in the Kernel, thus start with the deepest
        # interface (vif-c) and work the way up to the vif interfaces.
        for vlan in sorted(
            Section.sub_interfaces(self.ifname), key=lambda x: x.count('.'), reverse=True
        ):
            # A previous iteration may have already removed this interface as a
            # side effect - do not re-create it when instantiating Interface()
            if not Interface.exists(vlan):
                continue
            Interface(vlan).remove()

        # Stop WPA supplicant if EAPoL was in use
        netns = self.config['netns'] if 'netns' in self.config else None
        stop_systemd_unit(f'wpa_supplicant-wired@{self.ifname}', netns=netns)

        # remove all assigned IP addresses from interface - this is a bit redundant
        # as the kernel will remove all addresses on interface deletion, but we
        # cannot delete ALL interfaces, see below.
        #
        # This will internally stop DHCP(v6) if running
        self.flush_addrs()

        # Remove reverse-path filter entries before the interface is deleted.
        # Map keys are interface indexes resolved from ifname, so this must
        # happen while the interface still exists.
        self.set_ipv4_source_validation('disable')
        self.set_ipv6_source_validation('disable')

        # remove interface from conntrack VRF interface map
        self._del_interface_from_ct_iface_map()

        # Some interfaces - mainly veth pairs - should be properly de-configured
        # but not deleted. Deleting one veth pair member will delete the other,
        # we need need a way to skip the deletion.
        if skip_delete:
            return

        # ---------------------------------------------------------------------
        # Any class can define an eternal regex in its definition
        # interface matching the regex will not be deleted

        eternal = self.definition['eternal']
        if not eternal:
            self._delete()
        elif not re.match(eternal, self.ifname):
            self._delete()

    def _delete(self):
        # NOTE (Improvement):
        # after interface removal no other commands should be allowed
        # to be called and instead should raise an Exception:
        cmd = ['ip', 'link', 'del', 'dev', self.ifname]
        # for delete we can't get data from self.config{'netns'}
        netns = get_interface_namespace(self.ifname)
        if netns: cmd = ['ip', 'netns', 'exec', netns] + cmd
        return self._cmdl(cmd)

    def _nft_check_and_run(self, nft_command):
        # nft_command: list[str]
        # Check if deleting is possible first to avoid raising errors
        _, err = self._popen(f'nft --check {" ".join(nft_command)} 2>/dev/null')
        if not err:
            # Remove map element
            self._cmdl(['nft'] + nft_command)

    def _del_interface_from_ct_iface_map(self):
        nft_command = ['delete', 'element', 'inet', 'vrf_zones', 'ct_iface_map',
                        '{', f'"{self.ifname}"', '}']
        self._nft_check_and_run(nft_command)

    def _add_interface_to_ct_iface_map(self, vrf_table_id: int):
        nft_command = ['add', 'element', 'inet', 'vrf_zones', 'ct_iface_map',
                        '{', f'"{self.ifname}"', ':', str(vrf_table_id), '}']
        self._nft_check_and_run(nft_command)

    def get_ifindex(self):
        """
        Get interface index by name

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').get_ifindex()
        '2'
        """
        return int(self.get_interface('ifindex'))

    def get_min_mtu(self):
        """
        Get hardware minimum supported MTU

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').get_min_mtu()
        '60'
        """
        return int(self.get_interface('min_mtu'))

    def get_max_mtu(self):
        """
        Get hardware maximum supported MTU

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').get_max_mtu()
        '9000'
        """
        return int(self.get_interface('max_mtu'))

    def get_mtu(self):
        """
        Get/set interface mtu in bytes.

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').get_mtu()
        '1500'
        """
        return int(self.get_interface('mtu'))

    def set_mtu(self, mtu):
        """
        Get/set interface mtu in bytes.

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').set_mtu(1400)
        >>> Interface('eth0').get_mtu()
        '1400'
        """
        tmp = self.get_interface('mtu')
        if str(tmp) == mtu:
            return None
        return self.set_interface('mtu', mtu)

    def get_mac(self):
        """
        Get current interface MAC (Media Access Control) address used.

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').get_mac()
        '00:50:ab:cd:ef:00'
        """
        return self.get_interface('mac')

    def get_mac_synthetic(self):
        """
        Get a synthetic MAC address. This is a common method which can be called
        from derived classes to overwrite the get_mac() call in a generic way.

        NOTE: Tunnel interfaces have no "MAC" address by default. The content
              of the 'address' file in /sys/class/net/device contains the
              local-ip thus we generate a random MAC address instead

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').get_mac()
        '00:50:ab:cd:ef:00'
        """
        from hashlib import sha256

        # Get processor ID number
        cpu_id = ''
        for line in self._cmdl(['sudo', 'dmidecode', '-t', '4']).splitlines():
            if 'ID' in line:
                cpu_id = re.sub(r'.*ID:', '', line).replace(' ', '')
                break

        # XXX: T3894 - it seems not all systems have eth0 - get a list of all
        # available Ethernet interfaces on the system (without VLAN subinterfaces)
        # and then take the first one.
        all_eth_ifs = Section.interfaces('ethernet', vlan=False)
        first_mac = Interface(all_eth_ifs[0]).get_mac()

        sha = sha256()
        # Calculate SHA256 sum based on the CPU ID number, eth0 mac address and
        # this interface identifier - this is as predictable as an interface
        # MAC address and thus can be used in the same way
        sha.update(cpu_id.encode())
        sha.update(first_mac.encode())
        sha.update(self.ifname.encode())
        # Imported here rather than at module scope: netaddr is only needed
        # by this one method.
        from netaddr import EUI
        from netaddr import mac_unix_expanded

        # take the most significant 48 bits from the SHA256 string
        tmp = sha.hexdigest()[:12]
        # Convert pseudo random string into EUI format which now represents a
        # MAC address
        tmp = EUI(tmp).value
        # set locally administered bit in MAC address
        tmp |= 0xf20000000000
        # convert integer to "real" MAC address representation
        mac = EUI(hex(tmp).split('x')[-1])
        # change dialect to use : as delimiter instead of -
        mac.dialect = mac_unix_expanded
        return str(mac)

    def set_mac(self, mac):
        """
        Set interface MAC (Media Access Control) address to given value.

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').set_mac('00:50:ab:cd:ef:01')
        """

        # Case-insensitive: `ip -json` returns lowercase, the validator
        # accepts A-F. A case-only difference must not flap the link.
        current = self.get_mac()
        if (
            isinstance(current, str)
            and isinstance(mac, str)
            and mac.lower() == current.lower()
        ):
            return None

        # MAC address can only be changed if interface is in 'down' state
        prev_state = self.get_admin_state()
        if prev_state == 'up':
            self.set_admin_state('down')

        self.set_interface('mac', mac)

        # Turn an interface to the 'up' state if it was changed to 'down' by this function
        if prev_state == 'up':
            self.set_admin_state('up')

    def del_netns(self, netns: str) -> bool:
        """ Remove interface from given network namespace """
        # If network namespace does not exist then there is nothing to delete
        if not os.path.exists(f'/run/netns/{netns}'):
            return False

        # Check if interface exists in network namespace
        if is_netns_interface(self.ifname, netns):
            cmdl(['ip', 'link', 'del', 'dev', self.ifname], self.debug, netns=netns)
            return True
        return False

    def set_netns(self, netns: str) -> bool:
        """
        Add interface from given network namespace

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('dum0').set_netns('foo')
        """
        self._cmdl(['ip', 'link', 'set', 'dev', self.ifname, 'netns', netns])
        return True

    def get_vrf(self):
        """
        Get VRF from interface

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').get_vrf()
        """
        return self.get_interface('vrf')

    def set_vrf(self, vrf: str) -> bool:
        """
        Add/Remove interface from given VRF instance.

        Keyword arguments:
        vrf: VRF instance name or empty string (default VRF)

        Return True if VRF was changed, False otherwise

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').set_vrf('foo')
        >>> Interface('eth0').set_vrf()
        """
        # Don't allow for netns yet
        if 'netns' in self.config:
            return False

        tmp = self.get_vrf() or ''
        vrf = vrf or ''
        if tmp == vrf:
            return False

        # Get current VRF table ID
        old_vrf_tableid = get_vrf_tableid(self.ifname)

        # Always stop the DHCP client process to clean up routes within the VRF
        # where the process was originally started. There is no need to add a
        # condition to only call the method if "address dhcp" was defined, as
        # this is handled inside set_dhcp(v6) by only stopping if the daemon is
        # running. DHCP client process restart will be handled later on once the
        # interface is moved to the new VRF.
        self.set_dhcp(False)
        self.set_dhcpv6(False)

        # Move interface in/out of VRF
        self.set_interface('vrf', vrf)
        if vrf:
            # Get routing table ID number for VRF
            vrf_table_id = get_vrf_tableid(vrf)
            # Add map element with interface and zone ID
            if vrf_table_id and old_vrf_tableid != vrf_table_id:
                # delete old table ID from nftables if it has changed, e.g. interface moved to a different VRF
                self._del_interface_from_ct_iface_map()
                self._add_interface_to_ct_iface_map(vrf_table_id)
                return True
        else:
            if old_vrf_tableid != get_vrf_tableid(self.ifname):
                self._del_interface_from_ct_iface_map()
                return True

        return False

    def set_arp_cache_tmo(self, tmo):
        """
        Set ARP cache timeout value in seconds. Internal Kernel representation
        is in milliseconds.

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').set_arp_cache_tmo(40)
        """
        tmo = str(int(tmo) * 1000)
        tmp = self.get_interface('arp_cache_tmo')
        if tmp == tmo:
            return None
        return self.set_interface('arp_cache_tmo', tmo)

    def set_ipv6_cache_tmo(self, tmo):
        """
        Set IPv6 cache timeout value in seconds. Internal Kernel representation
        is in milliseconds.

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').set_ipv6_cache_tmo(40)
        """
        tmo = str(int(tmo) * 1000)
        tmp = self.get_interface('ipv6_cache_tmo')
        if tmp == tmo:
            return None
        return self.set_interface('ipv6_cache_tmo', tmo)

    def _cleanup_mss_rules(self, table, ifname):
        # table: list[str], e.g. ['raw'] or ['ip6', 'raw']
        results = self._cmdl(['nft', '-a', 'list', 'chain'] + table + ['VYOS_TCP_MSS']).split("\n")
        for line in results:
            if f'oifname "{ifname}"' in line:
                handle_search = re.search('handle (\d+)', line)
                if handle_search:
                    self._cmdl(['nft', 'delete', 'rule'] + table + ['VYOS_TCP_MSS', 'handle', handle_search[1]])

    def set_tcp_ipv4_mss(self, mss):
        """
        Set IPv4 TCP MSS value advertised when TCP SYN packets leave this
        interface. Value is in bytes.

        A value of 0 will disable the MSS adjustment

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').set_tcp_ipv4_mss(1340)
        """
        # Don't allow for netns yet
        if 'netns' in self.config:
            return None

        self._cleanup_mss_rules(['raw'], self.ifname)
        nft_prefix = ['nft', 'add', 'rule', 'raw', 'VYOS_TCP_MSS']
        base_cmd = ['oifname', f'"{self.ifname}"', 'tcp', 'flags', '&', '(syn|rst)', '==', 'syn']
        if mss == 'clamp-mss-to-pmtu':
            self._cmdl(nft_prefix + base_cmd + ['tcp', 'option', 'maxseg', 'size', 'set', 'rt', 'mtu'])
        elif int(mss) > 0:
            low_mss = str(int(mss) + 1)
            self._cmdl(nft_prefix + base_cmd + ['tcp', 'option', 'maxseg', 'size',
                       f'{low_mss}-65535', 'tcp', 'option', 'maxseg', 'size', 'set', str(mss)])

    def set_tcp_ipv6_mss(self, mss):
        """
        Set IPv6 TCP MSS value advertised when TCP SYN packets leave this
        interface. Value is in bytes.

        A value of 0 will disable the MSS adjustment

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').set_tcp_mss(1320)
        """
        # Don't allow for netns yet
        if 'netns' in self.config:
            return None

        self._cleanup_mss_rules(['ip6', 'raw'], self.ifname)
        nft_prefix = ['nft', 'add', 'rule', 'ip6', 'raw', 'VYOS_TCP_MSS']
        base_cmd = ['oifname', f'"{self.ifname}"', 'tcp', 'flags', '&', '(syn|rst)', '==', 'syn']
        if mss == 'clamp-mss-to-pmtu':
            self._cmdl(nft_prefix + base_cmd + ['tcp', 'option', 'maxseg', 'size', 'set', 'rt', 'mtu'])
        elif int(mss) > 0:
            low_mss = str(int(mss) + 1)
            self._cmdl(nft_prefix + base_cmd + ['tcp', 'option', 'maxseg', 'size',
                       f'{low_mss}-65535', 'tcp', 'option', 'maxseg', 'size', 'set', str(mss)])

    def set_arp_filter(self, arp_filter):
        """
        Filter ARP requests

        1 - Allows you to have multiple network interfaces on the same
            subnet, and have the ARPs for each interface be answered
            based on whether or not the kernel would route a packet from
            the ARP'd IP out that interface (therefore you must use source
            based routing for this to work). In other words it allows control
            of which cards (usually 1) will respond to an arp request.

        0 - (default) The kernel can respond to arp requests with addresses
            from other interfaces. This may seem wrong but it usually makes
            sense, because it increases the chance of successful communication.
            IP addresses are owned by the complete host on Linux, not by
            particular interfaces. Only for more complex setups like load-
            balancing, does this behaviour cause problems.
        """
        tmp = self.get_interface('arp_filter')
        if tmp == arp_filter:
            return None
        return self.set_interface('arp_filter', arp_filter)

    def set_arp_accept(self, arp_accept):
        """
        Define behavior for gratuitous ARP frames who's IP is not
        already present in the ARP table:
        0 - don't create new entries in the ARP table
        1 - create new entries in the ARP table

        Both replies and requests type gratuitous arp will trigger the
        ARP table to be updated, if this setting is on.

        If the ARP table already contains the IP address of the
        gratuitous arp frame, the arp table will be updated regardless
        if this setting is on or off.
        """
        tmp = self.get_interface('arp_accept')
        if tmp == arp_accept:
            return None
        return self.set_interface('arp_accept', arp_accept)

    def set_arp_announce(self, arp_announce):
        """
        Define different restriction levels for announcing the local
        source IP address from IP packets in ARP requests sent on
        interface:
        0 - (default) Use any local address, configured on any interface
        1 - Try to avoid local addresses that are not in the target's
            subnet for this interface. This mode is useful when target
            hosts reachable via this interface require the source IP
            address in ARP requests to be part of their logical network
            configured on the receiving interface. When we generate the
            request we will check all our subnets that include the
            target IP and will preserve the source address if it is from
            such subnet.

        Increasing the restriction level gives more chance for
        receiving answer from the resolved target while decreasing
        the level announces more valid sender's information.
        """
        tmp = self.get_interface('arp_announce')
        if tmp == arp_announce:
            return None
        return self.set_interface('arp_announce', arp_announce)

    def set_arp_ignore(self, arp_ignore):
        """
        Define different modes for sending replies in response to received ARP
        requests that resolve local target IP addresses:

        0 - (default): reply for any local target IP address, configured
            on any interface
        1 - reply only if the target IP address is local address
            configured on the incoming interface
        """
        tmp = self.get_interface('arp_ignore')
        if tmp == arp_ignore:
            return None
        return self.set_interface('arp_ignore', arp_ignore)

    def set_ipv4_forwarding(self, forwarding):
        """ Configure IPv4 forwarding. """
        tmp = self.get_interface('ipv4_forwarding')
        if tmp == forwarding:
            return None
        return self.set_interface('ipv4_forwarding', forwarding)

    def set_ipv4_directed_broadcast(self, forwarding):
        """ Configure IPv4 directed broadcast forwarding. """
        tmp = self.get_interface('ipv4_directed_broadcast')
        if tmp == forwarding:
            return None
        return self.set_interface('ipv4_directed_broadcast', forwarding)

    def _get_rpf_state(self, family):
        """Return the source validation state of the raw table: elements of
        the strict/loose interface sets and the strict map, and the handles
        of the vyos_rpfilter rules referencing each interface set."""
        table = json.loads(self._cmdl(['nft', '-j', 'list', 'table', family, 'raw']))
        elems = {}
        handles = {'rpfilter_strict_ifaces': [], 'rpfilter_loose_ifaces': []}
        for entry in table.get('nftables', []):
            for kind in ['set', 'map']:
                if kind not in entry or entry[kind]['name'] not in self.rpf_sets:
                    continue
                items = entry[kind].get('elem', [])
                if kind == 'map':
                    items = [key for key, _ in items]
                # an element with a counter is {'elem': {'val': ...}}
                elems[entry[kind]['name']] = [
                    item['elem']['val'] if isinstance(item, dict) else item
                    for item in items
                ]
            rule = entry.get('rule')
            if rule and rule.get('chain') == 'vyos_rpfilter':
                expr = json.dumps(rule.get('expr', []))
                for set_name, set_handles in handles.items():
                    if set_name in expr:
                        set_handles.append(str(rule['handle']))
        return elems, handles

    def _set_source_validation(self, family, mode):
        # Don't allow for netns yet
        if 'netns' in self.config:
            return None

        from subprocess import STDOUT

        elems, handles = self._get_rpf_state(family)
        strict_ifaces = elems.get('rpfilter_strict_ifaces', [])
        loose_ifaces = elems.get('rpfilter_loose_ifaces', [])

        rpf_dict = {
            'family': family,
            'iface': self.ifname,
            'mode': mode
        }

        strict_needs_rule = (len(strict_ifaces) == 0 or
                             (len(strict_ifaces) == 1 and self.ifname in strict_ifaces))
        loose_needs_rule = (len(loose_ifaces) == 0 or
                            (len(loose_ifaces) == 1 and self.ifname in loose_ifaces))

        if strict_needs_rule and handles['rpfilter_strict_ifaces']:
            rpf_dict['strict_handles'] = handles['rpfilter_strict_ifaces']
        if loose_needs_rule and handles['rpfilter_loose_ifaces']:
            rpf_dict['loose_handles'] = handles['rpfilter_loose_ifaces']

        if mode == 'strict' and strict_needs_rule:
            rpf_dict['strict_add'] = True
        if mode == 'loose' and loose_needs_rule:
            rpf_dict['loose_add'] = True

        # Disabling an interface listed nowhere, with no orphaned rule to
        # delete, would not change the ruleset
        if (mode == 'disable' and all(name in elems for name in self.rpf_sets) and
                not any(self.ifname in elems[name] for name in self.rpf_sets) and
                'strict_handles' not in rpf_dict and 'loose_handles' not in rpf_dict):
            return None

        rpf_template = '/run/nftables-source-validation.conf'
        render(rpf_template, 'firewall/nftables-source-validation.j2', rpf_dict)

        cmdl(
            ['nft', '-c', '--file', rpf_template],
            stderr=STDOUT,
            raising=ConfigError,
            message='Source validation nftables check failed',
        )
        cmdl(
            ['nft', '-f', rpf_template],
            stderr=STDOUT,
            raising=ConfigError,
            message='Failed to apply source validation nftables config',
        )
        return None

    def set_ipv4_source_validation(self, mode):
        """
        Set IPv4 reverse path validation

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').set_ipv4_source_validation('strict')
        """
        return self._set_source_validation('ip', mode)

    def set_ipv6_source_validation(self, mode):
        """
        Set IPv6 reverse path validation

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').set_ipv6_source_validation('strict')
        """
        return self._set_source_validation('ip6', mode)

    def set_ipv6_accept_ra(self, accept_ra):
        """
        Accept Router Advertisements; autoconfigure using them.

        It also determines whether or not to transmit Router Solicitations.
        If and only if the functional setting is to accept Router
        Advertisements, Router Solicitations will be transmitted.

        0 - Do not accept Router Advertisements.
        1 - (default) Accept Router Advertisements if forwarding is disabled.
        2 - Overrule forwarding behaviour. Accept Router Advertisements even if
            forwarding is enabled.
        """
        tmp = self.get_interface('ipv6_accept_ra')
        if tmp == accept_ra:
            return None
        return self.set_interface('ipv6_accept_ra', accept_ra)

    def set_ipv6_autoconf(self, autoconf):
        """
        Autoconfigure addresses using Prefix Information in Router
        Advertisements.
        """
        tmp = self.get_interface('ipv6_autoconf')
        if tmp == autoconf:
            return None
        rc = self.set_interface('ipv6_autoconf', autoconf)
        if autoconf == '0':
            flushed = self.flush_ipv6_slaac_addrs()
            self.flush_ipv6_slaac_routes(ra_addrs=flushed)
        return rc

    def add_ipv6_eui64_address(self, prefix):
        """
        Extended Unique Identifier (EUI), as per RFC2373, allows a host to
        assign itself a unique IPv6 address based on a given IPv6 prefix.

        Calculate the EUI64 from the interface's MAC, then assign it
        with the given prefix to the interface.
        """
        # T2863: only add a link-local IPv6 address if the interface returns
        # a MAC address. Interface types without one either provide a
        # synthetic MAC or opt out via _ipv6_default_link_local.
        mac = self.get_mac()
        if mac:
            eui64 = mac2eui64(mac, prefix)
            prefixlen = prefix.split('/')[1]
            return self.add_addr(f'{eui64}/{prefixlen}')
        return False

    def del_ipv6_eui64_address(self, prefix):
        """
        Delete the address based on the interface's MAC-based EUI64
        combined with the prefix address.
        """
        if is_ipv6(prefix):
            eui64 = mac2eui64(self.get_mac(), prefix)
            prefixlen = prefix.split('/')[1]
            self.del_addr(f'{eui64}/{prefixlen}')

    def set_ipv6_interface_identifier(self, identifier):
        """
        Set the interface identifier for IPv6 autoconf.
        """
        self._cmdl(['ip', 'token', 'set', identifier, 'dev', self.ifname])

    def del_ipv6_interface_identifier(self):
        """
        Delete the interface identifier for IPv6 autoconf.
        """
        self._cmdl(['ip', 'token', 'delete', 'dev', self.ifname])

    def set_ipv6_forwarding(self, forwarding):
        """
        Configure IPv6 interface-specific Host/Router behaviour.

        False:

        By default, Host behaviour is assumed.  This means:

        1. IsRouter flag is not set in Neighbour Advertisements.
        2. If accept_ra is TRUE (default), transmit Router
           Solicitations.
        3. If accept_ra is TRUE (default), accept Router
           Advertisements (and do autoconfiguration).
        4. If accept_redirects is TRUE (default), accept Redirects.

        True:

        If local forwarding is enabled, Router behaviour is assumed.
        This means exactly the reverse from the above:

        1. IsRouter flag is set in Neighbour Advertisements.
        2. Router Solicitations are not sent unless accept_ra is 2.
        3. Router Advertisements are ignored unless accept_ra is 2.
        4. Redirects are ignored.
        """
        tmp = self.get_interface('ipv6_forwarding')
        if tmp == forwarding:
            return None
        return self.set_interface('ipv6_forwarding', forwarding)

    def set_ipv6_dad_accept(self, dad):
        """Whether to accept DAD (Duplicate Address Detection)"""
        tmp = self.get_interface('ipv6_accept_dad')
        if tmp == dad:
            return None
        return self.set_interface('ipv6_accept_dad', dad)

    def set_ipv6_dad_messages(self, dad):
        """
        The amount of Duplicate Address Detection probes to send.
        Default: 1
        """
        tmp = self.get_interface('ipv6_dad_transmits')
        if tmp == dad:
            return None
        return self.set_interface('ipv6_dad_transmits', dad)

    def set_link_detect(self, link_filter):
        """
        Configure kernel response in packets received on interfaces that are 'down'

        0 - Allow packets to be received for the address on this interface
            even if interface is disabled or no carrier.

        1 - Ignore packets received if interface associated with the incoming
            address is down.

        2 - Ignore packets received if interface associated with the incoming
            address is down or has no carrier.

        Default value is 0. Note that some distributions enable it in startup
        scripts.

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').set_link_detect(1)
        """
        tmp = self.get_interface('link_detect')
        if tmp == link_filter:
            return None
        return self.set_interface('link_detect', link_filter)

    def get_alias(self):
        """
        Get interface alias name used by e.g. SNMP

        Example:
        >>> Interface('eth0').get_alias()
        'interface description as set by user'
        """
        return self.get_interface('alias')

    def set_alias(self, ifalias=''):
        """
        Set interface alias name used by e.g. SNMP

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').set_alias('VyOS upstream interface')

        to clear alias e.g. delete it use:

        >>> Interface('eth0').set_ifalias('')
        """
        tmp = self.get_interface('alias')
        if tmp == ifalias:
            return None
        self.set_interface('alias', ifalias)

    def get_admin_state(self):
        """
        Get interface administrative state. Function will return 'up' or 'down'

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').get_admin_state()
        'up'
        """
        return self.get_interface('admin_state')

    def set_admin_state(self, state):
        """
        Set interface administrative state to be 'up' or 'down'

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').set_admin_state('down')
        >>> Interface('eth0').get_admin_state()
        'down'
        """
        if state == 'up':
            self._admin_state_down_cnt -= 1
            if self._admin_state_down_cnt < 1:
                return self.set_interface('admin_state', state)
        else:
            self._admin_state_down_cnt += 1
            return self.set_interface('admin_state', state)

    def set_path_cost(self, cost):
        """
        Set interface path cost, only relevant for STP enabled interfaces

        Example:

        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').set_path_cost(4)
        """
        self.set_interface('path_cost', cost)

    def set_path_priority(self, priority):
        """
        Set interface path priority, only relevant for STP enabled interfaces

        Example:

        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').set_path_priority(4)
        """
        self.set_interface('path_priority', priority)

    def set_bpdu_guard(self, state):
        """
        Set BPDU guard state for a bridge port. When enabled, the port will be
        disabled if it receives a BPDU packet.

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').set_bpdu_guard(1)
        """
        self.set_interface('bpdu_guard', state)

    def set_root_guard(self, state):
        """
        Set root guard state for a bridge port. When enabled, the port will be
        disabled if it receives a superior BPDU that would make it a root port.

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').set_root_guard(1)
        """
        self.set_interface('root_guard', state)

    def set_port_isolation(self, on_or_off):
        """
        Controls whether a given port will be isolated, which means it will be
        able to communicate with non-isolated ports only. By default this flag
        is off.

        Use enable=1 to enable or enable=0 to disable

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth1').set_port_isolation('on')
        """
        self.set_interface('bridge_port_isolation', on_or_off)

    def set_learning(self, state):
        """
        Set MAC address learning state on a bridge port. When disabled,
        the bridge will not learn source MAC addresses from incoming frames on
        this port, causing all unknown unicast traffic to be flooded.

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').set_learning(0)
        """
        self.set_interface('learning', state)

    def set_bridge_port_flags(self, port_config: dict):
        """
        Apply the per-port bridge flags from the CLI member configuration
        (interfaces bridge <br> member interface <ifname>): isolated,
        bpdu-guard, root-guard and disable-learning.

        Flags absent from port_config are reset to the kernel default, so the
        call is idempotent. Interface must already be enslaved to the bridge.
        """
        if not self.ifname.startswith('wlan'):
            # private-vlan/port isolation cannot be set when lower link is a
            # wifi link, it will trigger: RTNETLINK answers: Operation not supported
            value = 'on' if 'isolated' in port_config else 'off'
            self.set_port_isolation(value)

        value = '1' if 'bpdu_guard' in port_config else '0'
        self.set_bpdu_guard(value)

        value = '1' if 'root_guard' in port_config else '0'
        self.set_root_guard(value)

        value = '0' if 'disable_learning' in port_config else '1'
        self.set_learning(value)

    def set_proxy_arp(self, enable):
        """
        Set per interface proxy ARP configuration

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').set_proxy_arp(1)
        """
        tmp = self.get_interface('proxy_arp')
        if tmp == enable:
            return None
        self.set_interface('proxy_arp', enable)

    def set_proxy_arp_pvlan(self, enable):
        """
        Private VLAN proxy arp.
        Basically allow proxy arp replies back to the same interface
        (from which the ARP request/solicitation was received).

        This is done to support (ethernet) switch features, like RFC
        3069, where the individual ports are NOT allowed to
        communicate with each other, but they are allowed to talk to
        the upstream router.  As described in RFC 3069, it is possible
        to allow these hosts to communicate through the upstream
        router by proxy_arp'ing. Don't need to be used together with
        proxy_arp.

        This technology is known by different names:
        In RFC 3069 it is called VLAN Aggregation.
        Cisco and Allied Telesyn call it Private VLAN.
        Hewlett-Packard call it Source-Port filtering or port-isolation.
        Ericsson call it MAC-Forced Forwarding (RFC Draft).

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').set_proxy_arp_pvlan(1)
        """
        tmp = self.get_interface('proxy_arp_pvlan')
        if tmp == enable:
            return None
        self.set_interface('proxy_arp_pvlan', enable)

    def get_addr_v4(self):
        """
        Retrieve assigned IPv4 addresses from given interface.
        This is done using the netifaces and ipaddress python modules.

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').get_addr_v4()
        ['172.16.33.30/24']
        """
        ipv4 = []
        if AF_INET in ifaddresses(self.config['ifname']):
            for v4_addr in ifaddresses(self.config['ifname'])[AF_INET]:
                # we need to manually assemble a list of IPv4 address/prefix
                prefix = '/' + \
                    str(IPv4Network('0.0.0.0/' + v4_addr['netmask']).prefixlen)
                ipv4.append(v4_addr['addr'] + prefix)
        return ipv4

    def get_addr_v6(self):
        """
        Retrieve assigned IPv6 addresses from given interface.
        This is done using the netifaces and ipaddress python modules.

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').get_addr_v6()
        ['fe80::20c:29ff:fe11:a174/64']
        """
        ipv6 = []
        if AF_INET6 in ifaddresses(self.config['ifname']):
            for v6_addr in ifaddresses(self.config['ifname'])[AF_INET6]:
                # Note that currently expanded netmasks are not supported. That means
                # 2001:db00::0/24 is a valid argument while 2001:db00::0/ffff:ff00:: not.
                # see https://docs.python.org/3/library/ipaddress.html
                prefix = '/' + v6_addr['netmask'].split('/')[-1]

                # we alsoneed to remove the interface suffix on link local
                # addresses
                v6_addr['addr'] = v6_addr['addr'].split('%')[0]
                ipv6.append(v6_addr['addr'] + prefix)
        return ipv6

    def get_addr(self):
        """
        Retrieve assigned IPv4 and IPv6 addresses from given interface.

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0').get_addr()
        ['172.16.33.30/24', 'fe80::20c:29ff:fe11:a174/64']
        """
        return self.get_addr_v4() + self.get_addr_v6()

    def add_addr(
        self, addr: str, vrf_changed: bool = False, mac_changed: bool = False
    ) -> bool:
        """
        Add IP(v6) address to interface. Address is only added if it is not
        already assigned to that interface. Address format must be validated
        and compressed/normalized before calling this function.

        addr: can be an IPv4 address, IPv6 address, dhcp or dhcpv6!
              IPv4: add IPv4 address to interface
              IPv6: add IPv6 address to interface
              dhcp: start dhclient (IPv4) on interface
              dhcpv6: start WIDE DHCPv6 (IPv6) on interface

        Returns False if address is already assigned and wasn't re-added.
        Example:
        >>> from vyos.ifconfig import Interface
        >>> j = Interface('eth0')
        >>> j.add_addr('192.0.2.1/24')
        >>> j.add_addr('2001:db8::ffff/64')
        >>> j.get_addr()
        ['192.0.2.1/24', '2001:db8::ffff/64']
        """
        # XXX: normalize/compress with ipaddress if calling functions don't?
        # is subnet mask always passed, and in the same way?

        # do not add same address twice
        if addr in self._addr:
            return False

        # get interface network namespace if specified
        netns = self.config.get('netns', None)

        # add to interface
        if addr == 'dhcp':
            self.set_dhcp(True, vrf_changed=vrf_changed, mac_changed=mac_changed)
        elif addr == 'dhcpv6':
            self.set_dhcpv6(True, vrf_changed=vrf_changed)
        elif not is_intf_addr_assigned(self.ifname, addr, netns=netns):
            tmp = ['ip', 'addr', 'add', addr, 'dev', self.ifname]
            # Add broadcast address for IPv4
            if is_ipv4(addr): tmp += ['brd', '+']
            self._cmdl(tmp)
        else:
            return False

        # add to cache
        self._addr.append(addr)

        return True

    def del_addr(self, addr: str) -> bool:
        """
        Delete IP(v6) address from interface. Address is only deleted if it is
        assigned to that interface. Address format must be exactly the same as
        was used when adding the address.

        addr: can be an IPv4 address, IPv6 address, dhcp or dhcpv6!
              IPv4: delete IPv4 address from interface
              IPv6: delete IPv6 address from interface
              dhcp: stop dhclient (IPv4) on interface
              dhcpv6: stop dhclient (IPv6) on interface

        Returns False if address isn't already assigned and wasn't deleted.
        Example:
        >>> from vyos.ifconfig import Interface
        >>> j = Interface('eth0')
        >>> j.add_addr('2001:db8::ffff/64')
        >>> j.add_addr('192.0.2.1/24')
        >>> j.get_addr()
        ['192.0.2.1/24', '2001:db8::ffff/64']
        >>> j.del_addr('192.0.2.1/24')
        >>> j.get_addr()
        ['2001:db8::ffff/64']
        """
        if not addr:
            raise ValueError()

        # get interface network namespace if specified
        netns = self.config.get('netns', None)

        # remove from interface
        if addr == 'dhcp':
            self.set_dhcp(False, release=True)
        elif addr == 'dhcpv6':
            self.set_dhcpv6(False)
        elif is_intf_addr_assigned(self.ifname, addr, netns=netns):
            self._cmdl(['ip', 'addr', 'del', addr, 'dev', self.ifname])
        else:
            return False

        # remove from cache
        if addr in self._addr:
            self._addr.remove(addr)

        return True

    def flush_addrs(self):
        """
        Flush all addresses from an interface, including DHCP.

        Will raise an exception on error.
        """
        # stop DHCP(v6) if running; RELEASE the v4 lease (ExecStop is -x)
        self.set_dhcp(False, release=True)
        self.set_dhcpv6(False)

        if not self.exists(self.ifname):
            return

        netns = get_interface_namespace(self.ifname)
        # flush all addresses
        cmdl(['ip', 'addr', 'flush', 'dev', self.ifname], self.debug, netns=netns)

    def flush_ipv6_slaac_addrs(self) -> list:
        """
        Flush all IPv6 addresses installed in response to router advertisement
        messages from this interface.

        Will raise an exception on error.
        Will return a list of flushed IPv6 addresses.
        """
        netns = get_interface_namespace(self.ifname)
        tmp = get_interface_address(self.ifname)
        if not tmp or 'addr_info' not in tmp:
            return

        # Parse interface IP addresses. Example data:
        # {'family': 'inet6', 'local': '2001:db8:1111:0:250:56ff:feb3:38c5',
        # 'prefixlen': 64, 'scope': 'global', 'dynamic': True,
        # 'mngtmpaddr': True, 'protocol': 'kernel_ra',
        # 'valid_life_time': 2591987, 'preferred_life_time': 14387}
        flushed = []
        for addr_info in tmp['addr_info']:
            if 'protocol' not in addr_info:
                continue
            if (addr_info['protocol'] == 'kernel_ra' and
                addr_info['scope'] == 'global'):
                # Flush IPv6 addresses installed by router advertisement
                ra_addr = f"{addr_info['local']}/{addr_info['prefixlen']}"
                flushed.append(ra_addr)
                cmdl(['ip', '-6', 'addr', 'del', 'dev', self.ifname, ra_addr], self.debug, netns=netns)
        return flushed

    def flush_ipv6_slaac_routes(self, ra_addrs: list=[]) -> None:
        """
        Flush IPv6 default routes installed in response to router advertisement
        messages from this interface.

        Will raise an exception on error.
        """
        # Find IPv6 connected prefixes for flushed SLAAC addresses
        connected = []
        for addr in ra_addrs if isinstance(ra_addrs, list) else []:
            connected.append(str(IPv6Interface(addr).network))

        netns = get_interface_namespace(self.ifname)

        tmp = cmdl(['ip', '-j', '-6', 'route', 'show', 'dev', self.ifname], self.debug, netns=netns)
        tmp = json.loads(tmp)
        # Parse interface routes. Example data:
        # {'dst': 'default', 'gateway': 'fe80::250:56ff:feb3:cdba',
        # 'protocol': 'ra', 'metric': 1024, 'flags': [], 'expires': 1398,
        # 'metrics': [{'hoplimit': 64}], 'pref': 'medium'}
        for route in tmp:
            # If it's a default route received from RA, delete it
            if (dict_search('dst', route) == 'default' and
                dict_search('protocol', route) == 'ra'):
                cmdl(['ip', '-6', 'route', 'del', 'default', 'via', route['gateway'], 'dev', self.ifname], self.debug, netns=netns)
            # Remove connected prefixes received from RA
            if dict_search('dst', route) in connected:
                # If it's a connected prefix, delete it
                cmdl(['ip', '-6', 'route', 'del', route['dst'], 'dev', self.ifname], self.debug, netns=netns)

        return None

    def add_to_bridge(self, bridge_dict):
        """
        Adds the interface to the bridge with the passed port config.

        Returns False if bridge doesn't exist.
        """

        # drop all interface addresses first
        self.flush_addrs()

        for bridge, bridge_config in bridge_dict.items():
            # add interface to bridge - use Section.klass to get BridgeIf class
            Section.klass(bridge)(bridge, create=True).add_port(self.ifname)

            # set bridge port path cost
            if 'cost' in bridge_config:
                self.set_path_cost(bridge_config['cost'])

            # set bridge port path priority
            if 'priority' in bridge_config:
                self.set_path_priority(bridge_config['priority'])

            # T9691: the bridge's own commit skips members that do not exist
            # yet (e.g. vxlan, bond, tunnel at boot), so the per-port flags
            # must also be applied when the member joins the bridge later
            self.set_bridge_port_flags(bridge_config)

            bridge_vlan_filter = Section.klass(bridge)(bridge, create=True).get_vlan_filter()

            if int(bridge_vlan_filter):
                cur_vlan_ids = get_vlan_ids(self.ifname)
                add_vlan = []
                native_vlan_id = None
                allowed_vlan_ids= []

                if 'native_vlan' in bridge_config:
                    vlan_id = bridge_config['native_vlan']
                    add_vlan.append(vlan_id)
                    native_vlan_id = vlan_id

                if 'allowed_vlan' in bridge_config:
                    for vlan in bridge_config['allowed_vlan']:
                        vlan_range = vlan.split('-')
                        if len(vlan_range) == 2:
                            for vlan_add in range(int(vlan_range[0]),int(vlan_range[1]) + 1):
                                add_vlan.append(str(vlan_add))
                                allowed_vlan_ids.append(str(vlan_add))
                        else:
                            add_vlan.append(vlan)
                            allowed_vlan_ids.append(vlan)

                # Remove redundant VLANs from the system
                for vlan in list_diff(cur_vlan_ids, add_vlan):
                    self._cmdl(['bridge', 'vlan', 'del', 'dev', self.ifname, 'vid', str(vlan), 'master'])

                for vlan in allowed_vlan_ids:
                    self._cmdl(['bridge', 'vlan', 'add', 'dev', self.ifname, 'vid', str(vlan), 'master'])
                # Setting native VLAN to system
                if native_vlan_id:
                    self._cmdl(['bridge', 'vlan', 'add', 'dev', self.ifname, 'vid', str(native_vlan_id), 'pvid', 'untagged', 'master'])

    def release_dhcp_lease(self) -> bool:
        """Send DHCPv4 RELEASE without racing systemd ExecStop / Restart=always.

        Sequence: runtime-mask so Restart=always cannot start a replacement;
        SIGKILL the unit (no ExecStop — systemctl stop would run dhclient -x
        and can block DefaultTimeoutStopSec after SIGKILL). Stock
        dhclient-script on -r; CONTROLLED_STOP skips the configd wait in
        98-vyos-static-routes when a commit already holds the lock. Restore
        the lease address (subnet-mask prefix, not /32) and a host route to
        the DHCP server so unicast RELEASE works after disable. Unmask last.

        Returns True if RELEASE was attempted or there was no lease to send.
        No lease skips dhclient -r. Mask and SIGKILL still run when the unit
        is live or a dhclient process matches the interface, so Restart=always
        cannot respawn. If neither is true, return without mask/unmask — those
        daemon-reload, and update() calls this for every non-DHCP interface.
        """
        from vyos.utils.network import get_interface_vrf

        interface = self.ifname
        systemd_service = f'dhclient@{interface}.service'
        lease_dir = directories['isc_dhclient_dir']
        conf = f'{lease_dir}/dhclient_{interface}.conf'
        release_pid = f'{lease_dir}/dhclient_{interface}.release.pid'
        temp_lf = f'{lease_dir}/dhclient_{interface}.release.leases'
        netns = self.config.get('netns')

        source_lease = None
        info = {}
        for path in (
            f'{lease_dir}/dhclient_{interface}.leases',
            f'{lease_dir}/dhclient_{interface}.lease',
        ):
            if os.path.isfile(path) and os.path.getsize(path) > 0:
                parsed = _isc_lease_info(path)
                # Do not keep `info` from an expired file: has_lease must
                # follow the record we will actually RELEASE.
                if _lease_usable(parsed):
                    info = parsed
                    source_lease = path
                    break
        has_lease = source_lease is not None
        # Nothing to release and nothing Restart=always can respawn. Skip
        # mask/unmask (two daemon-reloads per non-DHCP interface per commit).
        # Live includes activating, so auto-restart during RestartSec is not
        # treated as already stopped.
        if (
            not has_lease
            and not is_systemd_unit_live(systemd_service, netns=netns)
            and not process_named_running('dhclient', cmdline=interface)
        ):
            return True
        if has_lease:
            _write_temp_isc_lease(temp_lf, info, interface)

        vrf = get_interface_vrf(interface)
        if vrf == 'default':
            vrf = None

        released = False
        restored_link = False
        restored_cidr = None
        restored_route = None
        prev_route = None
        try:
            mask_code, _ = rc_cmd(
                ['systemctl', 'mask', '--runtime', systemd_service], netns=netns
            )
            if mask_code == 0:
                # Mask first so Restart=always cannot replace the client. Kill
                # even if ActiveState is still activating — Type=exec dhclient@
                # can already have a live process that would race dhclient -r.
                # Kill exit is not a gate: systemctl kill fails when already
                # inactive. Do not systemctl stop: ExecStop is dhclient -x and
                # waits DefaultTimeoutStopSec after SIGKILL (smoketest hang).
                rc_cmd(
                    [
                        'systemctl',
                        'kill',
                        '--kill-whom=all',
                        '-s',
                        'SIGKILL',
                        systemd_service,
                    ],
                    netns=netns,
                )

                if not has_lease:
                    # No DHCPRELEASE to send. Still masked+killed so
                    # Restart=always cannot respawn after address dhcp is gone.
                    released = True
                else:
                    lease_ip = info.get('addr')
                    pfx = info.get('prefixlen', 32)
                    server = info.get('server')
                    router = info.get('router')
                    link_code, _ = rc_cmd(
                        ['ip', 'link', 'show', 'dev', interface], netns=netns
                    )
                    if link_code == 0:
                        if not _iface_admin_up(interface, netns=netns):
                            rc_cmd(
                                ['ip', 'link', 'set', 'dev', interface, 'up'],
                                netns=netns,
                            )
                            restored_link = True
                        if lease_ip and not is_intf_addr_assigned(
                            interface, lease_ip, netns=netns
                        ):
                            cidr = f'{lease_ip}/{pfx}'
                            rc_cmd(
                                ['ip', 'addr', 'add', cidr, 'dev', interface],
                                netns=netns,
                            )
                            restored_cidr = cidr
                        if server:
                            # Same VRF as dhclient -r. If a route already exists
                            # (FRR static), do not replace it — restore would leave
                            # an unowned proto boot copy (alexk37).
                            code, out = rc_cmd(
                                ['ip', '-j', 'route', 'show', f'{server}/32'],
                                vrf=vrf,
                                netns=netns,
                            )
                            if code == 0 and out and out.strip() not in ('', '[]'):
                                try:
                                    prev = json.loads(out)
                                    if prev:
                                        prev_route = prev[0]
                                except (json.JSONDecodeError, IndexError, TypeError):
                                    prev_route = None
                            if prev_route is None:
                                if router:
                                    rcode, _ = rc_cmd(
                                        [
                                            'ip',
                                            'route',
                                            'replace',
                                            f'{server}/32',
                                            'via',
                                            router,
                                            'dev',
                                            interface,
                                        ],
                                        vrf=vrf,
                                        netns=netns,
                                    )
                                else:
                                    rcode, _ = rc_cmd(
                                        [
                                            'ip',
                                            'route',
                                            'replace',
                                            f'{server}/32',
                                            'dev',
                                            interface,
                                        ],
                                        vrf=vrf,
                                        netns=netns,
                                    )
                                if rcode == 0:
                                    restored_route = server

                    # Stock dhclient-script removes the address, default, and
                    # nameservers and runs user RELEASE hooks. Skip configd wait
                    # only when a commit already holds the lock (CONTROLLED_STOP).
                    from vyos.utils.commit import commit_in_progress

                    dhclient_r = ['/sbin/dhclient', '-4', '-r']
                    if commit_in_progress():
                        dhclient_r += ['-e', 'CONTROLLED_STOP=yes']
                    metric = _dhcp_if_metric(interface, self.config)
                    if metric:
                        dhclient_r += ['-e', f'IF_METRIC={metric}']
                    dhclient_r += [
                        '-cf',
                        conf,
                        '-pf',
                        release_pid,
                        '-lf',
                        temp_lf,
                        interface,
                    ]
                    target = router or server
                    if target:
                        _wait_dhcp_neigh(interface, target, vrf=vrf, netns=netns)
                    # Hang cap 8s. Kill the process group so a leftover
                    # dhclient-script cannot flush an address the replacement
                    # client already bound (alexk37).
                    _dhclient_release_run(dhclient_r, vrf=vrf, netns=netns, timeout=8)
                    released = True
        except Exception:
            released = False
        finally:
            # Unmask even when cleanup raises. os.remove used to catch only
            # FileNotFoundError, so any other OSError left dhclient@
            # runtime-masked and the next start failed.
            try:
                if restored_route and prev_route is None:
                    rc_cmd(
                        [
                            'ip',
                            'route',
                            'del',
                            f'{restored_route}/32',
                            'dev',
                            interface,
                        ],
                        vrf=vrf,
                        netns=netns,
                    )
                if restored_cidr:
                    rc_cmd(
                        ['ip', 'addr', 'del', restored_cidr, 'dev', interface],
                        netns=netns,
                    )
                if restored_link:
                    rc_cmd(['ip', 'link', 'set', 'dev', interface, 'down'], netns=netns)
                if os.path.isfile(release_pid):
                    try:
                        with open(release_pid) as f:
                            pid = int(f.read().strip())
                        os.kill(pid, 9)
                    except (ValueError, ProcessLookupError, OSError):
                        pass
                    try:
                        os.remove(release_pid)
                    except OSError:
                        pass
                try:
                    os.remove(temp_lf)
                except OSError:
                    pass
                if released:
                    for path in (
                        f'{lease_dir}/dhclient_{interface}.leases',
                        f'{lease_dir}/dhclient_{interface}.lease',
                    ):
                        try:
                            os.remove(path)
                        except OSError:
                            pass
                rc_cmd(['systemctl', 'reset-failed', systemd_service], netns=netns)
                # Kill while still masked so Restart=always cannot start a
                # replacement that would reacquire the lease (CodeRabbit).
                rc_cmd(
                    [
                        'systemctl',
                        'kill',
                        '--kill-whom=all',
                        '-s',
                        'SIGKILL',
                        systemd_service,
                    ],
                    netns=netns,
                )
            finally:
                rc_cmd(
                    ['systemctl', 'unmask', '--runtime', systemd_service], netns=netns
                )
        return released

    def set_dhcp(
        self,
        enable: bool,
        vrf_changed: bool = False,
        release: bool = False,
        mac_changed: bool = False,
    ):
        """
        Enable/Disable DHCP client on a given interface.

        release=True sends DHCPRELEASE (op-mode, delete address dhcp, VRF
        delete). Restart, disable, and VRF move pass release=False so the
        lease survives for INIT-REBOOT. mac_changed restarts the client so
        chaddr matches the new MAC.
        """
        if enable not in [True, False]:
            raise ValueError()

        config_base = directories['isc_dhclient_dir'] + '/dhclient'
        dhclient_config_file = f'{config_base}_{self.ifname}.conf'
        dhclient_lease_file = f'{config_base}_{self.ifname}.leases'
        systemd_override_file = f'/run/systemd/system/dhclient@{self.ifname}.service.d/10-override.conf'
        systemd_service = f'dhclient@{self.ifname}.service'

        # Rendered client configuration files require the apsolute config path
        self.config['isc_dhclient_dir'] = directories['isc_dhclient_dir']

        # 'up' check is mandatory b/c even if the interface is A/D, as soon as
        # the DHCP client is started the interface will be placed in u/u state.
        # This is not what we intended to do when disabling an interface.
        if enable and 'disable' not in self.config:
            if dict_search('dhcp_options.host_name', self.config) == None:
                # read configured system hostname.
                # maybe change to vyos-hostsd client ???
                hostname = 'vyos'
                hostname_file = '/etc/hostname'
                if os.path.isfile(hostname_file):
                    hostname = read_file(hostname_file)
                tmp = {'dhcp_options' : { 'host_name' : hostname}}
                self.config = dict_merge(tmp, self.config)

            render(systemd_override_file, 'dhcp-client/override.conf.j2', self.config)
            render(dhclient_config_file, 'dhcp-client/ipv4.j2', self.config)

            # Reload systemd unit definitions as some options are dynamically generated
            self._cmdl(['systemctl', 'daemon-reload'])

            netns = self.config['netns'] if 'netns' in self.config else None
            # Bounce when options, VRF, or MAC changed, or the client is not
            # running. restart runs ExecStop (dhclient -x). If the process is
            # already gone — the port was just handed back by a dataplane, or
            # Restart=always is between attempts — -x exits 1 and systemd fails
            # the restart, which fails the commit. Start in that case.
            running = is_systemd_service_active(systemd_service, netns=netns)
            if (
                vrf_changed
                or mac_changed
                or ('dhcp_options_changed' in self.config)
                or not running
            ):
                # A failed release/stop can leave a runtime mask. start/restart
                # of a masked unit exits 1 with no stdout.
                rc_cmd(
                    ['systemctl', 'unmask', '--runtime', systemd_service], netns=netns
                )
                rc_cmd(['systemctl', 'reset-failed', systemd_service], netns=netns)
                action = 'restart' if running else 'start'
                return self._cmdl(['systemctl', action, systemd_service])
        else:
            netns = self.config['netns'] if 'netns' in self.config else None
            released = False
            if release:
                released = self.release_dhcp_lease()
            else:
                # Already stopped: skip mask/unmask (two daemon-reloads per
                # disabled address-dhcp iface on every later commit).
                # Live includes activating/auto-restart, not ActiveState=active
                # only, so Restart=always cannot slip the skip.
                if not is_systemd_unit_live(
                    systemd_service, netns=netns
                ) and not process_named_running('dhclient', cmdline=self.ifname):
                    return None
                # Stop-only: mask then SIGKILL (not systemctl stop). ExecStop
                # is dhclient -x and can block after SIGKILL. Mask so
                # Restart=always cannot start a replacement.
                rc_cmd(['systemctl', 'mask', '--runtime', systemd_service], netns=netns)
                rc_cmd(
                    [
                        'systemctl',
                        'kill',
                        '--kill-whom=all',
                        '-s',
                        'SIGKILL',
                        systemd_service,
                    ],
                    netns=netns,
                )
            try:
                # Exact cmdline match (eth0 is not eth0.100). Kill every
                # remaining client, not only the first PID.
                for _ in range(8):
                    pid = process_named_running('dhclient', cmdline=self.ifname)
                    if not pid:
                        break
                    try:
                        os.kill(pid, 9)
                    except ProcessLookupError:
                        pass

                # Smoketests occasionally fail if the lease is not removed from the Kernel fast enough:
                # AssertionError: 2 unexpectedly found in {17: [{'addr': '52:54:00:00:00:00',
                # 'broadcast': 'ff:ff:ff:ff:ff:ff'}], 2: [{'addr': '192.0.2.103', 'netmask': '255.255.255.0',
                #
                # We will force removal of any dynamic IPv4 address from the interface
                tmp = get_interface_address(self.ifname)
                if tmp and 'addr_info' in tmp:
                    for address_dict in tmp['addr_info']:
                        # Only remove dynamic assigned addresses
                        if (
                            address_dict['family'] == 'inet'
                            and 'dynamic' in address_dict
                        ):
                            address = address_dict['local']
                            prefixlen = address_dict['prefixlen']
                            self.del_addr(f'{address}/{prefixlen}')

                # Keep the ISC lease DB on the stop-only path (VRF move, disable)
                # so the next start can INIT-REBOOT. Delete it only after an
                # explicit RELEASE.
                cleanup_files = [dhclient_config_file, systemd_override_file]
                if released:
                    cleanup_files.append(dhclient_lease_file)
                    cleanup_files.append(f'{config_base}_{self.ifname}.lease')
                for file in cleanup_files:
                    if os.path.isfile(file):
                        os.remove(file)
            finally:
                if not release:
                    try:
                        rc_cmd(
                            ['systemctl', 'reset-failed', systemd_service], netns=netns
                        )
                    finally:
                        rc_cmd(
                            ['systemctl', 'unmask', '--runtime', systemd_service],
                            netns=netns,
                        )

        return None

    def set_dhcpv6(self, enable: bool, vrf_changed: bool=False):
        """
        Enable/Disable DHCPv6 client on a given interface.
        """
        if enable not in [True, False]:
            raise ValueError()

        config_base = directories['dhcp6_client_dir']
        config_file = f'{config_base}/dhcp6c.{self.ifname}.conf'
        script_file = f'/etc/wide-dhcpv6/dhcp6c.{self.ifname}.script' # cannot live under /run b/c of noexec mount option
        systemd_override_file = f'/run/systemd/system/dhcp6c@{self.ifname}.service.d/10-override.conf'
        systemd_service = f'dhcp6c@{self.ifname}.service'

        # Rendered client configuration files require additional settings
        config = deepcopy(self.config)
        config['dhcp6_client_dir'] = directories['dhcp6_client_dir']
        config['dhcp6_script_file'] = script_file

        if enable and 'disable' not in config:
            render(systemd_override_file, 'dhcp-client/ipv6.override.conf.j2', config)
            render(config_file, 'dhcp-client/ipv6.j2', config)
            render(script_file, 'dhcp-client/dhcp6c-script.j2', config, permission=0o755)

            # Reload systemd unit definitions as some options are dynamically generated
            self._cmdl(['systemctl', 'daemon-reload'])

            netns = self.config['netns'] if 'netns' in self.config else None
            # We must ignore any return codes. This is required to enable
            # DHCPv6-PD for interfaces which are yet not up and running.
            if (vrf_changed or
                ('dhcpv6_options_changed' in self.config) or
                (not is_systemd_service_active(systemd_service, netns=netns))):
                return self._popen(f'systemctl restart {systemd_service}')
        else:
            # The override sets ConditionPathExists on the configuration file,
            # without the override the unit has no interface to run on
            if os.path.isfile(config_file):
                netns = self.config['netns'] if 'netns' in self.config else None
                stop_systemd_unit(systemd_service, netns=netns)
                os.remove(config_file)
            if os.path.isfile(script_file):
                os.remove(script_file)

        return None

    def set_mirror_redirect(self):
        # Please refer to the document for details
        #   - https://man7.org/linux/man-pages/man8/tc.8.html
        #   - https://man7.org/linux/man-pages/man8/tc-mirred.8.html

        # Don't allow for netns yet
        if 'netns' in self.config:
            return None

        # Our own mirror/redirect configuration
        self._apply_mirror_redirect(self.ifname, self.config)

        # Install the filters of interfaces mirroring or redirecting into us,
        # they could not do it themselves if we did not exist yet (T3089, T6393)
        for source_if, source_config in self.config.get('is_mirror_intf', {}).items():
            if not interface_exists(source_if):
                continue
            if self._mirror_redirect_installed(source_if, source_config):
                continue
            self._apply_mirror_redirect(source_if, source_config)

    def _mirred_filters(self, dev, parent):
        """tc(8) filters with a mirred action on dev/parent: (filter, target)"""
        out, _ = self._popen(f'tc -j filter show dev {dev} parent {parent}')
        for tc_filter in json.loads(out or '[]'):
            for action in dict_search('options.actions', tc_filter) or []:
                if action.get('kind') == 'mirred':
                    yield tc_filter, action.get('to_dev')

    def _mirror_redirect_installed(self, source_if, config):
        """Check if source_if has all of its tc(8) mirred filters into us"""
        parents = []
        for direction, target in config.get('mirror', {}).items():
            if target == self.ifname:
                parents.append('ffff:' if direction == 'ingress' else '1:')
        if config.get('redirect') == self.ifname:
            parents.append('ffff:')
        for parent in parents:
            targets = [target for _, target in self._mirred_filters(source_if, parent)]
            if self.ifname not in targets:
                return False
        return True

    def _apply_mirror_redirect(self, source_if, config):
        """
        Install the tc(8) mirror or redirect filters of source_if according to
        its configuration dictionary, we are either source_if or its target.
        """
        # clear existing ingess - ignore errors (e.g. "Error: Cannot find specified
        # qdisc on specified device") - we simply cleanup all stuff here
        if 'qos' not in config:
            self._popen(f'tc qdisc del dev {source_if} root 2>/dev/null')
            self._popen(f'tc qdisc del dev {source_if} ingress 2>/dev/null')
        else:
            # keep the QoS qdiscs and filters, only remove our own redirect filter
            self._popen(f'tc filter del dev {source_if} parent ffff: pref 65000 2>/dev/null')

        # Apply interface mirror policy
        if 'mirror' in config:
            for direction, target_if in config['mirror'].items():
                if not interface_exists(target_if):
                    Warning(
                        f'Mirror target "{target_if}" of "{source_if}" does not '
                        'exist yet, tc filter will be installed once it is created'
                    )
                    continue

                if direction == 'ingress':
                    handle = 'ffff: ingress'
                    parent = 'ffff:'
                elif direction == 'egress':
                    handle = '1: root prio'
                    parent = '1:'

                # Mirror traffic
                mirror_cmd  = f'tc qdisc add dev {source_if} handle {handle}; '
                # Export the mirrored traffic to the interface
                mirror_cmd += f'tc filter add dev {source_if} parent {parent} protocol '\
                              f'all prio 10 u32 match u32 0 0 flowid 1:1 action mirred '\
                              f'egress mirror dev {target_if}'
                _, err = self._popen(mirror_cmd)
                if err: print('tc filter for mirror port failed')

        # Apply interface traffic redirection policy
        elif 'redirect' in config:
            target_if = config['redirect']
            if not interface_exists(target_if):
                Warning(
                    f'Redirect target "{target_if}" of "{source_if}" does not '
                    'exist yet, tc filter will be installed once it is created'
                )
                return None

            # replace keeps an ingress qdisc of a QoS policy in place
            _, err = self._popen(f'tc qdisc replace dev {source_if} handle ffff: ingress')
            if err: print(f'tc qdisc add for redirect failed!')

            # Lowest priority: an ingress QoS policy polices and redirects the
            # traffic it matches first, see vyos.qos.base
            _, err = self._popen(f'tc filter add dev {source_if} parent ffff: protocol '\
                                 f'all prio 65000 u32 match u32 0 0 flowid 1:1 action mirred '\
                                 f'egress redirect dev {target_if}')
            if err: print('tc filter for redirect failed')

    def set_per_client_thread(self, enable):
        """
        Per-device control to enable/disable the threaded mode for all the napi
        instances of the given network device, without the need for a device up/down.

        User sets it to 1 or 0 to enable or disable threaded mode.

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('wg1').set_per_client_thread(1)
        """
        # In the case of a "virtual" interface like wireguard, the sysfs
        # node is only created once there is a peer configured. We can now
        # add a verify() code-path for this or make this dynamic without
        # nagging the user
        tmp = self._sysfs_get['per_client_thread']['location']
        if not os.path.exists(tmp):
            return None

        tmp = self.get_interface('per_client_thread')
        if tmp == enable:
            return None
        self.set_interface('per_client_thread', enable)

    def set_eapol(self) -> None:
        """ Take care about EAPoL supplicant daemon """
        # XXX: wpa_supplicant works on the source interface
        cfg_dir = '/run/wpa_supplicant'
        wpa_supplicant_conf = f'{cfg_dir}/{self.ifname}.conf'
        eapol_action='stop'

        if 'eapol' in self.config:
            # Imported here rather than at module scope: vyos.pki imports the
            # whole cryptography stack, which every consumer of vyos.ifconfig
            # would otherwise pay for on import. set_eapol() itself runs on
            # every ethernet/bond update, so keep it inside this guard too.
            # vyos/config.py and vyos/configverify.py defer vyos.pki the same way.
            from vyos.pki import find_chain
            from vyos.pki import encode_certificate
            from vyos.pki import load_certificate
            from vyos.pki import wrap_private_key

            # T3871: the template keys the identity off a MAC, which is no
            # longer a configuration node - read it off the device
            if 'hw_id' not in self.config:
                self.config['hw_id'] = read_file(f'/sys/class/net/{self.ifname}/address')
            render(wpa_supplicant_conf, 'ethernet/wpa_supplicant.conf.j2', self.config)

            cert_file_path = os.path.join(cfg_dir, f'{self.ifname}_cert.pem')
            cert_key_path = os.path.join(cfg_dir, f'{self.ifname}_cert.key')

            cert_name = self.config['eapol']['certificate']
            pki_cert = self.config['pki']['certificate'][cert_name]

            loaded_pki_cert = load_certificate(pki_cert['certificate'])
            loaded_ca_certs = {load_certificate(c['certificate'])
                for c in self.config['pki']['ca'].values()} if 'ca' in self.config['pki'] else {}

            cert_full_chain = find_chain(loaded_pki_cert, loaded_ca_certs)

            write_file(cert_file_path,
                    '\n'.join(encode_certificate(c) for c in cert_full_chain))
            write_file(cert_key_path, wrap_private_key(pki_cert['private']['key']))

            if 'ca_certificate' in self.config['eapol']:
                ca_cert_file_path = os.path.join(cfg_dir, f'{self.ifname}_ca.pem')
                ca_chains = []

                for ca_cert_name in self.config['eapol']['ca_certificate']:
                    pki_ca_cert = self.config['pki']['ca'][ca_cert_name]
                    loaded_ca_cert = load_certificate(pki_ca_cert['certificate'])
                    ca_full_chain = find_chain(loaded_ca_cert, loaded_ca_certs)
                    ca_chains.append(
                        '\n'.join(encode_certificate(c) for c in ca_full_chain))

                write_file(ca_cert_file_path, '\n'.join(ca_chains))

            eapol_action='reload-or-restart'

        # start/stop WPA supplicant service
        self._cmdl(['systemctl', eapol_action, f'wpa_supplicant-wired@{self.ifname}'])

        if 'eapol' not in self.config:
            # delete configuration on interface removal
            if os.path.isfile(wpa_supplicant_conf):
                os.unlink(wpa_supplicant_conf)

    def update(self, config):
        """ General helper function which works on a dictionary retrieved by
        get_config_dict(). It's main intention is to consolidate the scattered
        interface setup code and provide a single point of entry when working
        on any interface. """

        if self.debug:
            import pprint
            pprint.pprint(config)

        # Cache the configuration - it will be reused inside e.g. DHCP handler
        # XXX: maybe pass the option via __init__ in the future and rename this
        # method to apply()?
        self.config = config

        # A custom MAC wins; removing it restores the hardware address, which
        # T3871 takes from what naming recorded rather than from a
        # configuration node. A dataplane which has taken the port over leaves
        # no device to read it from, so the record is what is left. Neither is
        # there for a bridge or a tunnel, which is what keeps this a no-op for
        # them. Skip if bond member.
        mac_changed = False
        if 'is_bond_member' not in config:
            mac = config.get('mac') or recorded_mac(self.ifname)
            if not mac and os.path.exists(f'/sys/class/net/{self.ifname}/device'):
                mac = permanent_mac(self.ifname)
            if mac:
                # Case-insensitive, same as set_mac(). Otherwise an uppercase
                # configured MAC sets mac_changed on every commit and
                # restarts dhclient. The lease files stay: a client DB has
                # no hardware ethernet line, and deleting it on the commit
                # that applies a shared MAC drops a seeded INIT-REBOOT.
                live = self.get_mac()
                if not isinstance(live, str) or mac.lower() != live.lower():
                    mac_changed = True
                self.set_mac(mac)

        # If interface is connected to NETNS we don't have to check all other
        # settings like MTU/IPv6/sysctl values, etc.
        # Since the interface is pushed onto a separate logical stack
        # Configure NETNS
        if dict_search('netns', config) != None:
            if not is_netns_interface(self.ifname, self.config['netns']):
                self.set_netns(config.get('netns', ''))
        else:
            self.del_netns(config.get('netns', ''))

        # Update interface description
        self.set_alias(config.get('description', ''))

        # Ignore link state changes
        value = '2' if 'disable_link_detect' in config else '1'
        self.set_link_detect(value)

        # Configure assigned interface IP addresses. No longer
        # configured addresses will be removed first
        new_addr = config.get('address', [])

        # always ensure DHCP client is stopped (when not configured explicitly)
        if 'dhcp' not in new_addr:
            self.del_addr('dhcp')
        elif 'disable' in config:
            # address dhcp still configured: stop-only so INIT-REBOOT works.
            self.set_dhcp(False, release=False)

        # always ensure DHCPv6 client is stopped (when not configured as client
        # for IPv6 address or prefix delegation)
        dhcpv6pd = dict_search('dhcpv6_options.pd', config)
        dhcpv6pd = dhcpv6pd != None and len(dhcpv6pd) != 0
        if 'dhcpv6' not in new_addr and not dhcpv6pd:
            self.del_addr('dhcpv6')

        # determine IP addresses which are assigned to the interface and build a
        # list of addresses which are no longer in the dict so they can be removed
        if 'address_old' in config:
            for addr in list_diff(config['address_old'], new_addr):
                # we will delete all interface specific IP addresses if they are not
                # explicitly configured on the CLI
                if is_ipv6_link_local(addr):
                    eui64 = mac2eui64(self.get_mac(), link_local_prefix)
                    if addr != f'{eui64}/64':
                        self.del_addr(addr)
                else:
                    self.del_addr(addr)

        # XXX: Bind interface to given VRF or unbind it if vrf is not set. Unbinding
        # will call 'ip link set dev eth0 nomaster' which will also drop the
        # interface out of any bridge or bond - thus this is checked before.
        vrf_changed = False
        if 'is_bond_member' in config:
            bond_if = next(iter(config['is_bond_member']))
            tmp = get_interface_config(config['ifname'])
            if 'master' in tmp and tmp['master'] != bond_if:
                vrf_changed = self.set_vrf('')

        elif 'is_bridge_member' in config:
            bridge_if = next(iter(config['is_bridge_member']))
            tmp = get_interface_config(config['ifname'])
            if 'master' in tmp and tmp['master'] != bridge_if:
                vrf_changed = self.set_vrf('')
        else:
            vrf_changed = self.set_vrf(config.get('vrf', ''))

        # start DHCPv6 client when only PD was configured
        if dhcpv6pd:
            self.set_dhcpv6(True, vrf_changed=vrf_changed)

        # Add this section after vrf T4331
        for addr in new_addr:
            if addr == 'dhcp' and 'disable' in config:
                continue
            self.add_addr(addr, vrf_changed=vrf_changed, mac_changed=mac_changed)

        # Configure MSS value for IPv4 TCP connections
        tmp = dict_search('ip.adjust_mss', config)
        value = tmp if (tmp != None) else '0'
        self.set_tcp_ipv4_mss(value)

        # Configure ARP cache timeout in milliseconds - has default value
        tmp = dict_search('ip.arp_cache_timeout', config)
        value = tmp if (tmp != None) else '30'
        self.set_arp_cache_tmo(value)

        # Configure ARP filter configuration
        tmp = dict_search('ip.disable_arp_filter', config)
        value = '0' if (tmp != None) else '1'
        self.set_arp_filter(value)

        # Configure ARP accept
        tmp = dict_search('ip.enable_arp_accept', config)
        value = '1' if (tmp != None) else '0'
        self.set_arp_accept(value)

        # Configure ARP announce
        tmp = dict_search('ip.enable_arp_announce', config)
        value = '1' if (tmp != None) else '0'
        self.set_arp_announce(value)

        # Configure ARP ignore
        tmp = dict_search('ip.enable_arp_ignore', config)
        value = '1' if (tmp != None) else '0'
        self.set_arp_ignore(value)

        # Enable proxy-arp on this interface
        tmp = dict_search('ip.enable_proxy_arp', config)
        value = '1' if (tmp != None) else '0'
        self.set_proxy_arp(value)

        # Enable private VLAN proxy ARP on this interface
        tmp = dict_search('ip.proxy_arp_pvlan', config)
        value = '1' if (tmp != None) else '0'
        self.set_proxy_arp_pvlan(value)

        # IPv4 forwarding
        tmp = dict_search('ip.disable_forwarding', config)
        value = '0' if (tmp != None) else '1'
        self.set_ipv4_forwarding(value)

        # IPv4 directed broadcast forwarding
        tmp = dict_search('ip.enable_directed_broadcast', config)
        value = '1' if (tmp != None) else '0'
        self.set_ipv4_directed_broadcast(value)

        # IPv4 source-validation
        tmp = dict_search('ip.source_validation', config)
        value = tmp if (tmp != None) else 'disable'
        self.set_ipv4_source_validation(value)

        # IPv6 source-validation
        tmp = dict_search('ipv6.source_validation', config)
        value = tmp if (tmp != None) else 'disable'
        self.set_ipv6_source_validation(value)

        # MTU - Maximum Transfer Unit has a default value. It must ALWAYS be set
        # before mangling any IPv6 option. If MTU is less then 1280 IPv6 will be
        # automatically disabled by the kernel. Also MTU must be increased before
        # configuring any IPv6 address on the interface.
        if 'mtu' in config and dict_search('dhcp_options.mtu', config) == None:
            self.set_mtu(config.get('mtu'))

        # Configure MSS value for IPv6 TCP connections
        tmp = dict_search('ipv6.adjust_mss', config)
        value = tmp if (tmp != None) else '0'
        self.set_tcp_ipv6_mss(value)

        # IPv6 forwarding
        tmp = dict_search('ipv6.disable_forwarding', config)
        value = '0' if (tmp != None) else '1'
        self.set_ipv6_forwarding(value)

        # Delete old interface identifier
        # This should be before setting the accept_ra value
        old = dict_search('ipv6.address.interface_identifier_old', config)
        now = dict_search('ipv6.address.interface_identifier', config)
        if old and not now:
            # accept_ra of ra is required to delete the interface identifier
            self.set_ipv6_accept_ra('2')
            self.del_ipv6_interface_identifier()

        # Set IPv6 Interface identifier
        # This should be before setting the accept_ra value
        tmp = dict_search('ipv6.address.interface_identifier', config)
        if tmp:
            # accept_ra is required to set the interface identifier
            self.set_ipv6_accept_ra('2')
            self.set_ipv6_interface_identifier(tmp)

        # IPv6 router advertisements
        tmp = dict_search('ipv6.address.autoconf', config)
        value = '2' if (tmp != None) else '0'
        self.set_ipv6_accept_ra(value)

        # IPv6 address autoconfiguration
        tmp = dict_search('ipv6.address.autoconf', config)
        value = '1' if (tmp != None) else '0'
        self.set_ipv6_autoconf(value)

        # Whether to accept IPv6 DAD (Duplicate Address Detection) packets
        tmp = dict_search('ipv6.accept_dad', config)
        # Not all interface types got this CLI option, but if they do, there
        # is an XML defaultValue available
        if (tmp != None): self.set_ipv6_dad_accept(tmp)

        # IPv6 DAD tries
        tmp = dict_search('ipv6.dup_addr_detect_transmits', config)
        # Not all interface types got this CLI option, but if they do, there
        # is an XML defaultValue available
        if (tmp != None): self.set_ipv6_dad_messages(tmp)

        # Delete old IPv6 EUI64 addresses before changing MAC
        for addr in (dict_search('ipv6.address.eui64_old', config) or []):
            self.del_ipv6_eui64_address(addr)

        # Manage IPv6 link-local addresses
        if (
            not self._ipv6_default_link_local
            or dict_search('ipv6.address.no_default_link_local', config) != None
        ):
            self.del_ipv6_eui64_address(link_local_prefix)
        else:
            self.add_ipv6_eui64_address(link_local_prefix)

        # Add IPv6 EUI-based addresses
        tmp = dict_search('ipv6.address.eui64', config)
        if tmp:
            for addr in tmp:
                self.add_ipv6_eui64_address(addr)

        # Configure IPv6 base time in milliseconds - has default value
        tmp = dict_search('ipv6.base_reachable_time', config)
        value = tmp if (tmp != None) else '30'
        self.set_ipv6_cache_tmo(value)

        # re-add ourselves to any bridge we might have fallen out of
        if 'is_bridge_member' in config:
            tmp = config.get('is_bridge_member')
            self.add_to_bridge(tmp)

        # configure interface mirror or redirection target
        self.set_mirror_redirect()

        # enable/disable NAPI threading mode
        tmp = dict_search('per_client_thread', config)
        value = '1' if (tmp != None) else '0'
        self.set_per_client_thread(value)

        # Enable/Disable of an interface must always be done at the end of the
        # derived class to make use of the ref-counting set_admin_state()
        # function. We will only enable the interface if 'up' was called as
        # often as 'down'. This is required by some interface implementations
        # as certain parameters can only be changed when the interface is
        # in admin-down state. This ensures the link does not flap during
        # reconfiguration.
        state = 'down' if 'disable' in config else 'up'
        self.set_admin_state(state)

        # remove no longer required 802.1ad (Q-in-Q VLANs)
        ifname = config['ifname']
        for vif_s_id in config.get('vif_s_remove', {}):
            vif_s_ifname = f'{ifname}.{vif_s_id}'
            VLANIf(vif_s_ifname).remove()

        # create/update 802.1ad (Q-in-Q VLANs)
        for vif_s_id, vif_s_config in config.get('vif_s', {}).items():
            tmp = deepcopy(VLANIf.get_config())
            tmp['protocol'] = vif_s_config['protocol']
            tmp['source_interface'] = ifname
            tmp['vlan_id'] = vif_s_id

            # It is not possible to change the VLAN encapsulation protocol
            # "on-the-fly". For this "quirk" we need to actively delete and
            # re-create the VIF-S interface.
            vif_s_ifname = f'{ifname}.{vif_s_id}'
            if self.exists(vif_s_ifname):
                cur_cfg = get_interface_config(vif_s_ifname)
                protocol = dict_search('linkinfo.info_data.protocol', cur_cfg).lower()
                if protocol != vif_s_config['protocol']:
                    VLANIf(vif_s_ifname).remove()

            s_vlan = VLANIf(vif_s_ifname, **tmp)
            s_vlan.update(vif_s_config)

            # remove no longer required client VLAN (vif-c)
            for vif_c_id in vif_s_config.get('vif_c_remove', {}):
                vif_c_ifname = f'{vif_s_ifname}.{vif_c_id}'
                VLANIf(vif_c_ifname).remove()

            # create/update client VLAN (vif-c) interface
            for vif_c_id, vif_c_config in vif_s_config.get('vif_c', {}).items():
                tmp = deepcopy(VLANIf.get_config())
                tmp['source_interface'] = vif_s_ifname
                tmp['vlan_id'] = vif_c_id

                vif_c_ifname = f'{vif_s_ifname}.{vif_c_id}'
                c_vlan = VLANIf(vif_c_ifname, **tmp)
                c_vlan.update(vif_c_config)

        # remove no longer required 802.1q VLAN interfaces
        for vif_id in config.get('vif_remove', {}):
            vif_ifname = f'{ifname}.{vif_id}'
            VLANIf(vif_ifname).remove()

        # create/update 802.1q VLAN interfaces
        for vif_id, vif_config in config.get('vif', {}).items():
            vif_ifname = f'{ifname}.{vif_id}'
            tmp = deepcopy(VLANIf.get_config())
            tmp['source_interface'] = ifname
            tmp['vlan_id'] = vif_id

            # We need to ensure that the string format is consistent, and we need to exclude redundant spaces.
            sep = ' '
            if 'egress_qos' in vif_config:
                # Unwrap strings into arrays
                egress_qos_array = vif_config['egress_qos'].split()
                # The split array is spliced according to the fixed format
                tmp['egress_qos'] = sep.join(egress_qos_array)

            if 'ingress_qos' in vif_config:
                # Unwrap strings into arrays
                ingress_qos_array = vif_config['ingress_qos'].split()
                # The split array is spliced according to the fixed format
                tmp['ingress_qos'] = sep.join(ingress_qos_array)

            # Since setting the QoS control parameters in the later stage will
            # not completely delete the old settings,
            # we still need to delete the VLAN encapsulation interface in order to
            # ensure that the changed settings are effective.
            if self.exists(vif_ifname) and vlan_qos_changed(vif_ifname, tmp):
                VLANIf(vif_ifname).remove()

            vlan = VLANIf(vif_ifname, **tmp)
            vlan.update(vif_config)


class VLANIf(Interface):
    """ Specific class which abstracts 802.1q and 802.1ad (Q-in-Q) VLAN interfaces """
    def _create(self):
        # bail out early if interface already exists
        if self.exists(f'{self.ifname}'):
            return

        # If source_interface or vlan_id was not explicitly defined (e.g. when
        # calling  VLANIf('eth0.1').remove() we can define source_interface and
        # vlan_id here, as it's quiet obvious that it would be eth0 in that case.
        if 'source_interface' not in self.config:
            self.config['source_interface'] = '.'.join(self.ifname.split('.')[:-1])
        if 'vlan_id' not in self.config:
            self.config['vlan_id'] = self.ifname.split('.')[-1]

        cmd = ['ip', 'link', 'add', 'link', self.config['source_interface'],
               'name', self.ifname, 'type', 'vlan', 'id', str(self.config['vlan_id'])]
        if 'protocol' in self.config:
            cmd += ['protocol', self.config['protocol']]
        if 'ingress_qos' in self.config:
            # ingress_qos is a space-separated list of "from:to" mappings -
            # each one is its own argument to iproute2
            cmd += ['ingress-qos-map'] + self.config['ingress_qos'].split()
        if 'egress_qos' in self.config:
            cmd += ['egress-qos-map'] + self.config['egress_qos'].split()

        self._cmdl(cmd)

        # interface is always A/D down. It needs to be enabled explicitly
        self.set_admin_state('down')

    def set_admin_state(self, state):
        """
        Set interface administrative state to be 'up' or 'down'

        Example:
        >>> from vyos.ifconfig import Interface
        >>> Interface('eth0.10').set_admin_state('down')
        >>> Interface('eth0.10').get_admin_state()
        'down'
        """
        # A VLAN interface can only be placed in admin up state when
        # the lower interface is up, too
        lower_interface = glob(f'/sys/class/net/{self.ifname}/lower*/flags')[0]
        with open(lower_interface, 'r') as f:
            flags = f.read()
        # If parent is not up - bail out as we cannot bring up the VLAN.
        # Flags are defined in kernel source include/uapi/linux/if.h
        if not int(flags, 16) & 1:
            return None

        return super().set_admin_state(state)
