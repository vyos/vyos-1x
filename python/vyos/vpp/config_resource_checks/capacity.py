# Copyright (C) VyOS Inc.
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

# Estimate how much VPP main heap, stats segment, packet buffers and kernel
# memory a configuration needs, and refuse commits that would exhaust them.
#
# Two levels of checks, both built in get_config() and evaluated in verify():
#
# * Startup checks (StartupCheck, from ResourceCheck.for_startup, used by
#   vpp.py). Every commit handled by vpp.py restarts VPP, so the whole
#   candidate configuration is checked against the limits VPP is going to be
#   started with: main-heap-size, stats segment size, buffers-per-numa and
#   free system memory. FIB entries that are not static routes (dynamic
#   routing, connected, special) are taken from the live FIB.
#
# * Runtime headroom checks (RuntimeCheck, from ResourceCheck.for_runtime,
#   used by the feature config scripts). The estimated growth of the whole
#   commit over the running configuration is added to the current use read
#   from the VPP stats segment. One check is built per commit and shared by
#   all scripts of the commit (see CommitState). A script that schedules a
#   VPP restart passes vpp_restart=True and gets a startup check instead.
#   Memory that VPP keeps for deleted features (ACL, IPFIX, bridge, ...) is
#   tracked in HeldResources, recorded after every commit by the post-commit
#   hook 'vyos-vpp-held-resources'.
#
# ResourceCheck.for_status (StatusReport) gives the same numbers for
# 'show vpp status resources'.
#
# Not estimated: memory that grows with traffic, such as NAT44 and CGNAT
# sessions. The gap between the error threshold and 100% is its headroom.
#
# Thresholds come from 'vpp settings resource-check threshold warning|error'.
# 'vpp settings resource-check disable' turns the checks off.
# Like the rest of 'vpp settings', changing these restarts VPP,
# and vpp.py re-checks the configuration with the new values. Commits that
# put back a configuration that ran before (boot, VPP failure handler,
# commit-confirm revert) only warn.

import contextlib
import ipaddress
import os
import re

from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace

import psutil

from vyos import ConfigError
from vyos.base import Warning
from vyos.config import Config
from vyos.config import config_dict_merge
from vyos.defaults import commit_confirm_revert_marker
from vyos.defaults import vpp_failure_handler_marker
from vyos.logger import syslog
from vyos.utils.boot import boot_configuration_complete
from vyos.utils.convert import bytes_to_human
from vyos.utils.convert import human_to_bytes
from vyos.utils.dict import dict_search
from vyos.utils.file import read_file
from vyos.utils.file import read_json
from vyos.utils.file import write_json
from vyos.vpp.config_resource_checks import cost_model as cm

STATS_SOCKET = '/run/vpp/stats.sock'
STATS_TIMEOUT = 3

# Sticky resources held by the running VPP (see HeldResources). /run is
# cleared on reboot; a VPP restart is detected by the VPP process identity.
HELD_RESOURCES_FILE = '/run/vyos-vpp-held-resources.json'

# Attribute of the Config object that holds the per-commit state (CommitState)
COMMIT_STATE_KEY = 'vpp_resource_check_commit_state'

RESOURCES = {
    'heap': {
        'label': 'Main heap',
        'unit': 'bytes',
        'hint': 'Increase "vpp settings resource-allocation memory main-heap-size" '
        'or reduce the configuration.',
    },
    'statseg': {
        'label': 'Stats segment',
        'unit': 'bytes',
        'hint': 'Increase "vpp settings resource-allocation memory stats size" '
        'or reduce the configuration.',
    },
    'buffers': {
        'label': 'Packet buffers',
        'unit': 'buffers',
        'hint': 'Increase "vpp settings resource-allocation buffers buffers-per-numa" '
        'or reduce the number of interfaces with a kernel tap.',
    },
    'kernel': {
        'label': 'Kernel memory for linux-cp taps',
        'unit': 'bytes',
        'hint': 'Free system memory or reduce the number of interfaces with a kernel tap.',
    },
}

RUNTIME_BUFFERS_HINT = (
    'The buffer pool is fixed while VPP runs. Set an explicit '
    '"vpp settings resource-allocation buffers buffers-per-numa", or commit '
    'this change together with a change that restarts VPP.'
)

# Every config script of a commit checks the whole commit: the details are
# given by the first one, later ones refuse with this
REFUSED_AGAIN = (
    'VPP resource limits exceeded by this commit as a whole '
    '(details above); this part is refused too'
)

REFUSAL_SUFFIX = (
    'The commit is checked as a whole: every VPP-related part of it is '
    'refused, also parts that need no extra resources. Reduce the largest '
    'additions or commit them separately.\n'
    'To commit anyway, raise "vpp settings resource-check threshold error" '
    'or set "vpp settings resource-check disable".'
)

# 'show ip[6] fib summary': '<prefix length> <count>' rows
FIB_SUMMARY_ROW = re.compile(r'^\s*(\d+)\s+(\d+)\s*$')

# Buffer pool gauges of the stats segment
BUFFER_POOL_COUNTER = re.compile(
    r'^/buffer-pools/(?P<pool>[^/]+)/(?P<kind>cached|used|available)$'
)

# 'interfaces vpp' types that get a linux-cp kernel tap
VPP_TAP_IFACE_TYPES = ('loopback', 'bonding', 'vxlan', 'gre', 'ipip')

# Objects whose first instance also pays a one-time feature cost
OBJECT_FEATURE = {
    'bridge': 'bridge',
    'xconnect': 'xconnect',
    'vrf': 'vrf',
    'static_arp': 'static_arp',
    'sflow_interface': 'sflow',
    'ipfix_interface': 'ipfix',
}

CONFIG_ARGS = dict(
    key_mangling=('-', '_'),
    get_first_key=True,
    no_tag_node_value_mangle=True,
)


def _format(resource: str, value: float) -> str:
    """Human-readable amount of a resource"""

    if RESOURCES[resource]['unit'] == 'buffers':
        buffers = int(round(value))
        return f'{buffers} buffers'

    return bytes_to_human(max(0, int(round(value))))


def _as_list(value) -> list:
    if value is None:
        return []

    if isinstance(value, (dict, list, tuple)):
        return list(value)

    return [value]


def _settings_with_defaults(conf: Config, effective: bool = False) -> dict:
    """'vpp settings' of the candidate or running configuration, with defaults"""

    settings = conf.get_config_dict(
        ['vpp', 'settings'], effective=effective, **CONFIG_ARGS
    )
    defaults = conf.get_config_defaults(**settings.kwargs, recursive=True)

    return config_dict_merge(defaults, settings)


@contextlib.contextmanager
def _root_level(conf: Config):
    """Temporary set the config level at the root and restore the level after"""

    level = conf.get_level()
    conf.set_level([])
    try:
        yield
    finally:
        conf.set_level(level)


def _get_memory_available() -> int:
    """Return the available virtual memory in bytes"""

    virtual_memory = psutil.virtual_memory()
    return virtual_memory.available


def _exception2warning(exception: Exception):
    """Create a warning indicating that the VPP resource check was skipped"""

    message = f'VPP resource check skipped: {exception}!'
    Warning(message)
    syslog.exception(message)


def _refusal_exemption() -> str | None:
    """
    Why this commit only warns instead of refusing, or None. These commits put
    back a configuration that ran before: refusing them would leave VPP down
    or an unconfirmed change in place.
    """

    if not boot_configuration_complete():
        return 'loading the boot configuration'

    # vpp-failure-handler re-applies 'vpp' (reset_section.py vpp --reload)
    if os.path.exists(vpp_failure_handler_marker):
        return 'restoring VPP after a failure'

    # commit-confirm reverts to the last confirmed configuration
    pid = read_file(commit_confirm_revert_marker, defaultonfailure='')
    if pid.isdigit() and psutil.pid_exists(int(pid)):
        return 'reverting an unconfirmed commit'

    return None


def object_cost(name: str, workers: int) -> dict:
    """Cost of one object of the given type at W workers, per resource"""

    spec = cm.OBJECTS[name]
    statseg = cm.value_at(spec.get('statseg'), workers)
    statseg += spec.get('statseg_per_thread', 0) * (workers + 1)

    return {
        'heap': cm.value_at(spec.get('heap'), workers),
        'statseg': statseg,
        'buffers': (
            spec.get('buffers', 0) + (cm.tap_buffers(workers) if spec.get('tap') else 0)
        ),
        'kernel': spec.get('kernel', 0),
    }


def feature_cost(name: str, workers: int) -> dict:
    """One-time cost of a feature at W workers, per resource"""

    spec = cm.FEATURES[name]
    return {
        'heap': cm.value_at(spec.get('heap'), workers),
        'statseg': cm.value_at(spec.get('statseg'), workers),
        'buffers': 0,
        'kernel': 0,
    }


@dataclass
class Thresholds:
    """'vpp settings resource-check' settings"""

    warning: int
    error: int
    disabled: bool

    @classmethod
    def from_settings(cls, settings: dict) -> 'Thresholds':
        """From 'vpp settings' with the defaults of the XML definition merged"""

        resource_check = settings['resource_check']
        warning = resource_check['threshold']['warning']
        error = resource_check['threshold']['error']

        return cls(
            warning=int(warning),
            error=int(error),
            disabled='disable' in resource_check,
        )

    def warning_limit(self, limit: float) -> float:
        return limit * self.warning / 100

    def error_limit(self, limit: float) -> float:
        return limit * self.error / 100

    def level(self, projected: float, limit: float) -> str | None:
        """'error', 'warning' or None for the projected use of a resource"""

        if projected > self.error_limit(limit):
            return 'error'

        if projected > self.warning_limit(limit):
            return 'warning'

        return None


@dataclass(frozen=True)
class Finding:
    """Result of a check for one resource"""

    level: str  # 'error' or 'warning'
    resource: str
    message: str

    # An error only shown as a warning (see _refusal_exemption)
    ignored: bool = False


@dataclass
class EstimateItem:
    """Estimated demand of one part of a configuration"""

    label: str  # '1024 IPv4 routes'
    kind: str  # 'IPv4 routes'
    cost: dict  # resource -> amount


@dataclass
class ResourceEstimate:
    """Estimated absolute demand of a configuration"""

    total: dict
    # 'base', 'feature:<name>' or 'object:<name>' -> EstimateItem
    items: dict

    def grows_over(self, other: 'ResourceEstimate') -> bool:
        """This estimate needs more of any resource than the other one"""

        return any(self.total[res] > other.total[res] for res in RESOURCES)

    def largest(self, resource: str, baseline: 'ResourceEstimate' = None, count=3):
        """
        Items that take most of a resource, or that add most to it compared
        with a baseline estimate. Returns [(label, amount)].
        """
        amounts = []
        for key, item in self.items.items():
            amount = item.cost[resource]
            label = item.label

            if baseline is not None:
                other = baseline.items.get(key)
                amount -= other.cost[resource] if other else 0
                label = item.kind

            if amount > 0:
                amounts.append((label, amount))

        amounts.sort(key=lambda entry: entry[1], reverse=True)
        return amounts[:count]

    def largest_text(self, resource: str, baseline: 'ResourceEstimate' = None) -> str:
        return '\n'.join(
            f'  - {label} ({_format(resource, amount)})'
            for label, amount in self.largest(resource, baseline)
        )


@dataclass
class ResourceCounts:
    """Objects of a configuration that use VPP resources"""

    workers: int = 0
    cpu_cores: int = 0
    features: dict = field(default_factory=lambda: dict.fromkeys(cm.FEATURES, False))
    objects: dict = field(default_factory=lambda: dict.fromkeys(cm.OBJECTS, 0))

    @classmethod
    def from_config(cls, conf: Config, effective: bool = False) -> 'ResourceCounts':
        """
        Count the running (effective=True) or candidate configuration.
        Both do not change during a commit: counted once per commit and
        shared by all checks of the commit (see CommitState). Do not change
        the returned counts.
        """

        state = CommitState.of(conf)
        attr = 'running_counts' if effective else 'candidate_counts'

        counts = getattr(state, attr)
        if counts is None:
            counts = cls()
            with _root_level(conf):
                counts._collect(conf, effective)

            setattr(state, attr, counts)

        return counts

    def _collect(self, conf: Config, effective: bool):
        def _get_config(path: list) -> dict:
            config = conf.get_config_dict(path, effective=effective, **CONFIG_ARGS)
            return config or {}

        features = self.features
        objects = self.objects

        vpp = _get_config(['vpp'])
        settings = vpp.get('settings') or {}

        cpu_cores = dict_search('resource_allocation.cpu_cores', settings)
        self.cpu_cores = int(cpu_cores or 1)
        self.workers = self.cpu_cores - 1

        # Interfaces handled by VPP; used to find addresses and ARP entries
        # that end up in VPP
        vpp_ifaces = set()

        def _add_interface(name: str, iface_conf: dict):
            vpp_ifaces.add(name)
            objects['address'] += self._count_addresses(iface_conf)

            for suffix, vif_conf in self._vlans(iface_conf):
                vpp_ifaces.add(f'{name}.{suffix}')
                objects['vlan'] += 1
                objects['address'] += self._count_addresses(vif_conf)

        # DPDK NICs and their VLANs
        vpp_ethernet = tuple((settings.get('interface') or {}).keys())
        objects['ethernet'] = len(vpp_ethernet)
        ethernet = _get_config(['interfaces', 'ethernet'])
        for eth in vpp_ethernet:
            _add_interface(eth, ethernet.get(eth) or {})

        # VPP interfaces with a kernel tap and their VLANs
        interfaces_vpp = _get_config(['interfaces', 'vpp'])
        for iface_type in VPP_TAP_IFACE_TYPES:
            for name, iface_conf in (interfaces_vpp.get(iface_type) or {}).items():
                objects[iface_type] += 1
                _add_interface(name, iface_conf or {})

        # Bridges and xconnects cost nearly nothing beyond their member
        # interfaces, but the first one of each sets up L2 tables
        objects['bridge'] = len(interfaces_vpp.get('bridge') or {})
        objects['xconnect'] = len(interfaces_vpp.get('xconnect') or {})

        # Static routes in the main table, in non-main kernel tables
        # ('protocols static table') and in VRFs. linux-cp syncs all of them
        # into VPP FIB tables. Routes from dynamic routing are not in the
        # configuration; the startup check takes them from the live FIB, the
        # runtime check from live usage.
        static = _get_config(['protocols', 'static'])
        vrfs = _get_config(['vrf', 'name'])

        route_sources = [static]
        for table in (static.get('table') or {}).values():
            if table:
                route_sources.append(table)

        for vrf_conf in vrfs.values():
            vrf_static = dict_search('protocols.static', vrf_conf or {})
            if vrf_static:
                route_sources.append(vrf_static)

        ipv4_routes = (len(src.get('route') or {}) for src in route_sources)
        ipv6_routes = (len(src.get('route6') or {}) for src in route_sources)

        objects['ipv4_route'] = sum(ipv4_routes)
        objects['ipv6_route'] = sum(ipv6_routes)
        objects['vrf'] = len(vrfs)

        # Static ARP entries on VPP interfaces
        for ifname, arp_conf in (dict_search('arp.interface', static) or {}).items():
            if ifname in vpp_ifaces:
                objects['static_arp'] += len((arp_conf or {}).get('address') or {})

        # ACL
        acl_ip = dict_search('acl.ip', vpp) or {}
        objects['acl_ip_rule'] = self._count_rules(acl_ip.get('tag_name') or {})
        bindings = 0
        for iface_conf in (acl_ip.get('interface') or {}).values():
            for direction in ('input', 'output'):
                direction_conf = (iface_conf or {}).get(direction) or {}
                bindings += len(direction_conf.get('acl_tag') or {})

        objects['acl_ip_binding'] = bindings
        # The plugin allocates its per-thread tables when the first ACL is bound
        features['acl_ip'] = bindings > 0

        acl_mac = dict_search('acl.mac', vpp) or {}
        objects['acl_mac_rule'] = self._count_rules(acl_mac.get('tag_name') or {})

        # NAT44
        nat44 = dict_search('nat.nat44', vpp) or {}
        features['nat44'] = bool(nat44)
        objects['nat44_static'] = len(dict_search('static.rule', nat44) or {})
        objects['nat44_exclude'] = len(dict_search('exclude.rule', nat44) or {})

        # CGNAT: the cost is per inside host
        cgnat = dict_search('nat.cgnat', vpp) or {}
        for rule_conf in (cgnat.get('rule') or {}).values():
            inside_prefix = (rule_conf or {}).get('inside_prefix')
            if not inside_prefix:
                continue

            try:
                network = ipaddress.ip_network(inside_prefix, strict=False)
            except ValueError:
                continue

            objects['cgnat_rule'] += 1
            objects['cgnat_host'] += network.num_addresses

        objects['cgnat_exclude'] = len(dict_search('exclude.rule', cgnat) or {})

        # sFlow and IPFIX
        objects['sflow_interface'] = len(_as_list(dict_search('sflow.interface', vpp)))
        ipfix = vpp.get('ipfix') or {}
        if ipfix.get('collector'):
            objects['ipfix_interface'] = len(ipfix.get('interface') or {})

        # Features paid for by their first object
        for name, feature in OBJECT_FEATURE.items():
            if objects[name]:
                features[feature] = True

    @staticmethod
    def _count_addresses(iface_conf: dict) -> int:
        """Static addresses of an interface (DHCP and similar are ignored)"""

        addresses = _as_list(iface_conf.get('address'))
        return sum(1 for addr in addresses if '/' in str(addr))

    @staticmethod
    def _vlans(iface_conf: dict):
        """Yield (suffix, config) for every VLAN sub-interface"""

        for vid, vif_conf in (iface_conf.get('vif') or {}).items():
            yield str(vid), vif_conf or {}

        for sid, vif_s_conf in (iface_conf.get('vif_s') or {}).items():
            vif_s_conf = vif_s_conf or {}
            yield str(sid), vif_s_conf

            for cid, vif_c_conf in (vif_s_conf.get('vif_c') or {}).items():
                yield f'{sid}.{cid}', vif_c_conf or {}

    @staticmethod
    def _count_rules(tag_names: dict) -> int:
        return sum(len((tag or {}).get('rule') or {}) for tag in tag_names.values())

    @property
    def lcp_taps(self) -> int:
        """Number of linux-cp kernel taps"""

        items = self.objects.items()
        return sum(count for name, count in items if cm.OBJECTS[name].get('tap'))

    def copy(self) -> 'ResourceCounts':
        """A copy that can be changed without changing these counts"""

        return replace(self, features=dict(self.features), objects=dict(self.objects))

    def on_running_vpp(self, running: 'ResourceCounts') -> 'ResourceCounts':
        """
        These counts with what only a VPP restart changes taken from the
        running configuration: workers and DPDK NICs. For checks against the
        VPP that runs now, which keeps them until vpp.py restarts it.
        """

        counts = self.copy()
        counts.workers = running.workers
        counts.cpu_cores = running.cpu_cores
        counts.objects['ethernet'] = running.objects['ethernet']

        return counts

    def merge_sticky(self, running: 'ResourceCounts') -> 'ResourceCounts':
        """
        These counts plus the memory of the running configuration that VPP
        keeps after deletion (ACL, IPFIX, bridge, xconnect, sFlow, VRF).
        Deleting these frees nothing until VPP restarts.
        """

        merged = self.copy()
        for name, spec in cm.FEATURES.items():
            if spec.get('sticky') and running.features.get(name):
                merged.features[name] = True

        for name, spec in cm.OBJECTS.items():
            if spec.get('sticky'):
                values = (self.objects.get(name, 0), running.objects.get(name, 0))
                merged.objects[name] = max(values)

        return merged

    def with_live_fib(
        self, live_fib: dict | None, running: 'ResourceCounts | None'
    ) -> 'ResourceCounts':
        """
        These counts plus the FIB entries of the running VPP that are not
        static routes of the running configuration: dynamic routing,
        connected and interface host routes, default and special entries.
        Those stay when VPP restarts; the running static routes are replaced
        by the static routes of these counts. They are counted as their own
        objects, so estimates and messages keep them apart from static routes.

        Static routes of the running configuration that are not in the FIB
        (next hop unreachable) can make the live count lower than the
        running static count; the other entries are then counted as none.

        Candidate and running counts get the same number of these entries, so
        they do not change the growth of a commit, only the current use.
        """

        counts = self.copy()

        for family in ('ipv4', 'ipv6'):
            live = (live_fib or {}).get(family, 0)
            running_static = running.objects[f'{family}_route'] if running else 0
            counts.objects[f'{family}_fib_other'] = max(0, live - running_static)

        return counts

    def estimate(self) -> ResourceEstimate:
        """Estimated absolute demand per resource"""

        workers = self.workers
        items = {}

        base_cost = {
            'heap': cm.value_at(cm.BASE['heap'], workers),
            'statseg': cm.value_at(cm.BASE['statseg'], workers),
            'buffers': cm.value_at(cm.BASE['buffers'], workers),
            'kernel': 0,
        }
        items['base'] = EstimateItem('VPP itself', 'VPP itself', base_cost)

        for name, enabled in self.features.items():
            if enabled:
                label = f'{cm.FEATURES[name]["label"]}, one-time cost'
                cost = feature_cost(name, workers)
                items[f'feature:{name}'] = EstimateItem(label, label, cost)

        for name, count in self.objects.items():
            if count:
                cost = object_cost(name, workers)
                kind = cm.OBJECTS[name]['label']
                total_cost = {res: count * cost[res] for res in RESOURCES}
                items[f'object:{name}'] = EstimateItem(
                    f'{count} {kind}', kind, total_cost
                )

        total = {}
        for res in RESOURCES:
            total[res] = sum(item.cost[res] for item in items.values())

        return ResourceEstimate(total=total, items=items)


@dataclass
class ResourceUsage:
    """Size and current use of a resource in the running VPP"""

    total: float
    used: float


@dataclass
class CommitState:
    """
    State shared by all resource checks of one commit, kept on the Config
    object, which vyos-configd shares between all config scripts of a commit
    and their dependents (vyos.configdep keeps its per-commit state there too).
    A script run outside vyos-configd gets its own Config object and state.
    """

    # Resources already reported
    errors: set = field(default_factory=set)
    warnings: set = field(default_factory=set)

    # Configuration counts (see ResourceCounts.from_config)
    candidate_counts: ResourceCounts | None = None
    running_counts: ResourceCounts | None = None

    # Runtime check of the commit, by vpp_restart (see ResourceCheck.for_runtime)
    runtime_checks: dict = field(default_factory=dict)

    # FIB entry counts of the running VPP (see live_fib)
    _live_fib: dict | None = None
    _live_fib_read: bool = False

    # vpp.py restarted VPP after its startup check passed
    vpp_restarted: bool = False

    @classmethod
    def of(cls, conf: Config) -> 'CommitState':
        state = getattr(conf, COMMIT_STATE_KEY, None)
        if state is None:
            state = cls()
            setattr(conf, COMMIT_STATE_KEY, state)

        return state

    def live_fib(self) -> dict | None:
        """FIB entry counts of the running VPP, read once per commit"""

        if not self._live_fib_read:
            self._live_fib = Telemetry.read_fib_counts()
            self._live_fib_read = True

        return self._live_fib


class HeldResources:
    """
    Sticky features and objects (ACL, IPFIX, bridge, xconnect, sFlow, VRF)
    that were configured at any time since VPP last started. VPP keeps their
    memory after deletion until it restarts, so the running configuration
    alone does not show it, and the stats segment shows it only after its
    next refresh (every 10 seconds).

    The record belongs to one VPP process and is dropped when VPP restarts.
    It only ever holds what was applied, never a candidate that may still
    fail:
      - vpp.py starts an empty record after it (re)started VPP
      - the post-commit hook 'vyos-vpp-held-resources' adds the sticky parts
        of the running configuration after every commit. A failed part of a
        commit is not in the running configuration, so it is not recorded.
        This also covers commits that add a sticky feature without running
        a check (no growth, checks disabled).
      - every runtime check adds the running configuration too, in case a
        hook did not run
    """

    @classmethod
    def record_running(cls, conf: Config):
        """
        Add the sticky parts of the running configuration to the record.
        Called by the post-commit hook.
        """

        if not Telemetry.vpp_running() or not conf.exists_effective(['vpp']):
            return

        cls.update(ResourceCounts.from_config(conf, effective=True))

    @staticmethod
    def _vpp_instance() -> str | None:
        """Identity of the running VPP process: pid and start time"""

        for proc in psutil.process_iter(['name', 'pid', 'create_time']):
            if proc.info['name'] == 'vpp_main':
                pid, create_time = proc.info['pid'], proc.info['create_time']
                return f'{pid}:{create_time}'

        return None

    @classmethod
    def _read(cls, instance: str) -> dict:
        record = read_json(HELD_RESOURCES_FILE, defaultonfailure={})
        return record if record.get('vpp') == instance else {}

    @staticmethod
    def _to_counts(record: dict, workers: int) -> ResourceCounts:
        counts = ResourceCounts(workers=workers)
        for name in record.get('features', []):
            if name in counts.features:
                counts.features[name] = True

        for name, count in record.get('objects', {}).items():
            if name in counts.objects:
                counts.objects[name] = int(count)

        return counts

    @classmethod
    def load(cls, workers: int) -> ResourceCounts | None:
        """What the running VPP holds, without recording anything"""

        instance = cls._vpp_instance()
        if not instance:
            return None

        return cls._to_counts(cls._read(instance), workers)

    @classmethod
    def reset(cls):
        """
        Start an empty record for a freshly started VPP. What the commit
        applies is added by the post-commit hook once it is applied.
        """

        cls._write(cls._vpp_instance(), ResourceCounts(), {})

    @classmethod
    def update(cls, counts: ResourceCounts) -> ResourceCounts | None:
        """
        Add the sticky parts of a configuration to the record of the running
        VPP and return everything it holds, or None if VPP is not running
        """

        instance = cls._vpp_instance()
        if not instance:
            return None

        updated = cls._write(instance, counts, cls._read(instance))
        return cls._to_counts(updated, counts.workers)

    @staticmethod
    def _write(instance: str | None, counts: ResourceCounts, record: dict) -> dict:
        if not instance:
            return record

        features = set(record.get('features', []))
        objects = dict(record.get('objects', {}))

        for name, spec in cm.FEATURES.items():
            if spec.get('sticky') and counts.features.get(name):
                features.add(name)

        for name, spec in cm.OBJECTS.items():
            if spec.get('sticky'):
                objects[name] = max(objects.get(name, 0), counts.objects.get(name, 0))

        updated = {'vpp': instance, 'features': sorted(features), 'objects': objects}

        if updated != record:
            write_json(HELD_RESOURCES_FILE, updated, defaultonfailure=None)

        return updated


class Telemetry:
    """Reads the running VPP; every reader returns None if VPP is not running"""

    @staticmethod
    def vpp_running() -> bool:
        return os.path.exists(STATS_SOCKET)

    @staticmethod
    def _mem_usage(values: dict, name: str) -> ResourceUsage | None:
        """
        Parse a '/mem/<heap>' counter: a simple counter vector whose first
        row holds [total, used, free, ...] bytes. All zero until VPP's stats
        collector first runs, up to 10 seconds after VPP started: not known yet.
        """

        try:
            row = values[name][0]
            usage = ResourceUsage(total=int(row[0]), used=int(row[1]))
        except (KeyError, TypeError, IndexError, ValueError):
            return None

        return usage if usage.total > 0 else None

    @classmethod
    def read_usage(cls) -> dict | None:
        """
        {resource: ResourceUsage} from the VPP stats segment. VPP refreshes
        the memory counters every 10 seconds.
        """

        if not cls.vpp_running():
            return None

        patterns = [r'^/mem/main heap$', r'^/mem/stat segment$', r'^/buffer-pools/']
        try:
            from vpp_papi.vpp_stats import VPPStats

            stats = VPPStats(socketname=STATS_SOCKET, timeout=STATS_TIMEOUT)
            try:
                names = stats.ls(patterns)
                values = stats.dump(names)
            finally:
                stats.disconnect()
        except Exception:
            # No live values: the checks fall back to estimates
            syslog.exception('VPP resource check: cannot read the stats segment')
            return None

        usage = {}
        heap = cls._mem_usage(values, '/mem/main heap')
        if heap:
            usage['heap'] = heap

        statseg = cls._mem_usage(values, '/mem/stat segment')
        if statseg:
            usage['statseg'] = statseg

        pools = {}
        for name, value in values.items():
            match = BUFFER_POOL_COUNTER.match(name)
            if match and isinstance(value, (int, float)):
                kind = match['kind']
                pools.setdefault(match['pool'], {})[kind] = int(value)

        total = sum(sum(pool.values()) for pool in pools.values())
        # The buffer gauges are zero until the stats collector first runs
        if total > 0:
            available = sum(pool.get('available', 0) for pool in pools.values())
            used = total - available
            usage['buffers'] = ResourceUsage(total=total, used=used)

        return usage or None

    @staticmethod
    def _fib_summary_count(output: str) -> int:
        """Sum the 'Count' column of 'show ip[6] fib summary'"""

        count = 0
        for line in output.splitlines():
            match = FIB_SUMMARY_ROW.match(line)
            if match:
                count += int(match.group(2))

        return count

    @classmethod
    def read_fib_counts(cls) -> dict | None:
        """
        Number of IPv4 and IPv6 FIB entries in the running VPP, all tables:
        static and dynamic routes, connected and interface host routes,
        default and special entries
        """

        if not cls.vpp_running():
            return None

        try:
            from vyos.vpp import VPPControl

            # One attempt without a pause: on failure the checks count the
            # configured routes only, which must not delay the commit
            vpp = VPPControl(attempts=1, interval=0)
            try:
                ipv4_output = vpp.cli_cmd('show ip fib summary').reply or ''
                ipv4 = cls._fib_summary_count(ipv4_output)

                ipv6_output = vpp.cli_cmd('show ip6 fib summary').reply or ''
                ipv6 = cls._fib_summary_count(ipv6_output)
            finally:
                vpp.disconnect()
        except Exception:
            # No live FIB: the startup check counts configured routes only
            syslog.exception('VPP resource check: cannot read the FIB summary')
            return None

        return {'ipv4': ipv4, 'ipv6': ipv6}


def startup_limits(settings: dict, lcp_taps: int | None = None) -> dict:
    """
    Resource sizes configured in 'vpp settings' (defaults merged). 'auto'
    buffers are computed when lcp_taps is given, otherwise left out.
    """
    from vyos.vpp.config_resource_checks import memory as mem_checks

    resource_allocation = settings['resource_allocation']
    main_heap = str(resource_allocation['memory']['main_heap_size'])
    statseg = str(resource_allocation['memory']['stats']['size'])

    limits = {
        'heap': int(main_heap) if main_heap.isdigit() else human_to_bytes(main_heap),
        'statseg': int(statseg) if statseg.isdigit() else human_to_bytes(statseg),
    }

    buffers = str(resource_allocation['buffers']['buffers_per_numa'])
    if buffers.isdigit():
        limits['buffers'] = int(buffers)
    elif lcp_taps is not None:
        limits['buffers'] = mem_checks.buffers_required(settings, lcp_taps=lcp_taps)

    return limits


def max_routes(settings: dict, ipv6: bool = False) -> dict:
    """
    Estimated maximum number of IPv4/IPv6 FIB entries for the given settings
    (defaults merged), up to the error threshold, limited by main heap and by
    stats segment. An upper bound: other features and the live FIB are not
    taken into account. A resource the model gives no per-route cost is left
    out.
    """

    workers = int(settings['resource_allocation']['cpu_cores']) - 1
    thresholds = Thresholds.from_settings(settings)

    limits = startup_limits(settings)
    route = object_cost('ipv6_route' if ipv6 else 'ipv4_route', workers)

    result = {}
    for resource in ('heap', 'statseg'):
        if route[resource] <= 0:
            continue

        error_threshold = thresholds.error_limit(limits[resource])
        free = error_threshold - cm.value_at(cm.BASE[resource], workers)
        result[resource] = max(0, int(free / route[resource]))

    return result


@dataclass
class ResourceCheck:
    """
    Everything a resource check needs, collected in get_config() (where the
    Config object is available) and evaluated in verify(). Estimates are
    computed once when the check is built: every config script of a commit
    calls verify() on the same runtime check.

    Built by the factories below, which return one of the subclasses:
      - for_startup -> StartupCheck: the whole candidate against the limits
        VPP will be started with
      - for_runtime -> RuntimeCheck: the growth of the commit against the VPP
        that runs now (or a StartupCheck when the script restarts VPP)
      - for_status -> StatusReport: 'show vpp status resources'
    """

    workers: int
    cpu_cores: int
    thresholds: Thresholds
    limits: dict

    # Estimate the check is about: the candidate configuration (startup,
    # runtime) or the running one (status)
    estimate: ResourceEstimate

    # Estimate of the running configuration, if any
    baseline: ResourceEstimate | None = None

    # {resource: ResourceUsage} read from the running VPP
    usage: dict = field(default_factory=dict)
    memory_available: int = 0

    # Why errors are only warnings in this commit (see _refusal_exemption)
    exemption: str | None = None

    # State shared by all resource checks of one commit (see CommitState)
    _commit_state: CommitState = field(
        default_factory=CommitState,
        repr=False,
        compare=False,
    )

    @classmethod
    def for_startup(
        cls, conf: Config, settings: dict, candidate: ResourceCounts | None = None
    ) -> 'StartupCheck | None':
        """
        Check of the whole candidate configuration against the limits VPP
        will be started with. Called from vpp.py get_config() before VPP is
        restarted; 'settings' are the candidate settings with 'auto' buffers
        already computed. None when the checks are disabled.
        """

        try:
            with _root_level(conf):
                instance = StartupCheck.build(conf, settings, candidate)
        except Exception as e:
            # A failing estimate must never block a commit
            _exception2warning(e)
            return None

        return instance

    @classmethod
    def for_runtime(
        cls, conf: Config, vpp_restart: bool = False
    ) -> 'ResourceCheck | None':
        """
        Check of a change against the VPP that runs now. Called from
        get_config() of the feature config scripts. None when there is nothing
        to check: VPP is not configured or not running yet, the checks are
        disabled, vpp.py already restarted VPP in this commit after its
        startup check of the whole candidate passed, or the change does not
        grow any resource.

        A 'vpp settings' change in the same commit does not skip this check:
        it only takes effect once vpp.py passed its startup check and
        restarted VPP. If vpp.py refuses, VPP keeps running unchanged and the
        feature changes of the commit still go into it.

        vpp_restart: the calling script schedules a VPP restart for this
        commit (vpp.py as a dependent). The whole candidate is then checked
        against the startup limits (a StartupCheck), before the script applies
        anything: the restart frees all memory, including what deleted
        features still hold.
        """

        state = CommitState.of(conf)

        # vpp.py restarted VPP in this commit after its startup check of the
        # whole candidate passed: nothing left to check
        if state.vpp_restarted:
            return None

        # Every script of the commit checks the commit as a whole, so all of
        # them get the same check, built by the first one: configuration
        # parsed and compared once, live values read once and before any
        # script of the commit applied its growth
        if vpp_restart not in state.runtime_checks:
            try:
                with _root_level(conf):
                    instance = RuntimeCheck.build(conf, vpp_restart)
            except Exception as e:
                # A failing estimate must never block a commit
                _exception2warning(e)
                instance = None

            state.runtime_checks[vpp_restart] = instance

        return state.runtime_checks[vpp_restart]

    @classmethod
    def for_status(cls, conf: Config) -> 'StatusReport | None':
        """
        Current state for 'show vpp status resources'. 'conf' holds the
        running configuration (op mode). None if VPP is not configured.
        """

        return StatusReport.build(conf)

    def findings(self) -> list:
        """[Finding] of this check"""

        return []

    def _verify(self):
        findings = self.findings()
        errors = [f for f in findings if f.level == 'error']
        warnings = [f for f in findings if f.level == 'warning']
        state = self._commit_state

        if errors and not self.exemption:
            # Every config script of the commit checks the whole commit, so
            # later scripts find the same shortfall. Give the details once;
            # later scripts still refuse, with a short message.
            new_errors = [f.message for f in errors if f.resource not in state.errors]
            state.errors.update(f.resource for f in errors)

            if not new_errors:
                raise ConfigError(REFUSED_AGAIN)

            raise ConfigError('\n'.join(new_errors) + f'\n{REFUSAL_SUFFIX}')

        ignored = []
        for f in errors:
            ignored.append(
                Finding(
                    level='warning',
                    resource=f.resource,
                    message=f'Ignored while {self.exemption}: {f.message}',
                    ignored=True,
                )
            )

        # A warning is shown once per resource and commit, and not at all
        # after an error for that resource
        for finding in ignored + warnings:
            resource = finding.resource
            if resource in state.errors or resource in state.warnings:
                continue

            state.warnings.add(resource)
            Warning(finding.message)

            if finding.ignored:
                # Also logged: the failure handler and commit-confirm run
                # without a terminal that shows the warning
                syslog.warning(f'VPP resource check: {finding.message}')

    def verify(self):
        """Raise ConfigError for errors, print warnings for the rest"""

        try:
            self._verify()
        except ConfigError:
            raise
        except Exception as e:
            # A failing verify must never block a commit
            _exception2warning(e)

    def _kernel_limit(self, in_use: ResourceEstimate | None) -> float:
        """
        Free system memory plus the kernel memory of the taps that exist now:
        given back when they are recreated (startup), or part of the same
        budget (runtime, status)
        """

        return self.memory_available + (in_use.total['kernel'] if in_use else 0)

    def _current(self, resource: str, in_use: ResourceEstimate) -> float:
        """
        Current use of a resource: the estimate of the running configuration,
        or the live value when VPP reports more (memory kept after deletion,
        traffic)
        """

        current = in_use.total[resource]
        if resource in self.usage:
            current = max(current, self.usage[resource].used)

        return current

    def _live_limits(self, in_use: ResourceEstimate) -> dict:
        """Limits of the running VPP: live sizes where VPP reports them"""

        limits = self.limits.copy()
        for resource, usage in self.usage.items():
            limits[resource] = usage.total

        limits['kernel'] = self._kernel_limit(in_use)
        return limits

    @staticmethod
    def format_status(data: dict) -> str:
        """Text output of 'show vpp status resources' (see StatusReport.status)"""

        from tabulate import tabulate

        def _amount(entry: dict, key: str, percentage: bool = False) -> str:
            value = entry.get(key)
            if value is None:
                return '-'
            return f'{value}%' if percentage else _format(entry['resource'], value)

        thresholds = data['thresholds']
        thresholds_checks = thresholds['checks']
        threshold_warning = thresholds['warning']
        threshold_error = thresholds['error']

        out = [
            f'Workers: {data["workers"]}',
            f'CPU-cores: {data["cpu_cores"]}',
            f'Resource checks: {thresholds_checks} '
            f'(warning at {threshold_warning}%, error at {threshold_error}%)',
        ]

        if not data['live_data']:
            out.append(
                'No live values from VPP yet (VPP not running, or started less '
                'than 10 seconds ago): values are estimates only'
            )

        out.append('')

        table = []
        for entry in data['resources']:
            row = [
                entry['label'],
                _amount(entry, 'limit'),
                _amount(entry, 'used_live'),
                _amount(entry, 'estimated'),
                _amount(entry, 'utilization', percentage=True),
                _amount(entry, 'available'),
            ]
            table.append(row)

        headers = [
            'Resource',
            'Limit',
            'In use (live)',
            'Estimated',
            'Used',
            f'Free to {threshold_error}% (error limit)',
        ]
        out.append(tabulate(table, headers=headers, tablefmt='simple'))

        out.append('')
        out.append('Largest consumers (estimated):')
        for entry in data['resources']:
            if not entry['largest']:
                continue

            items = []
            for item in entry['largest']:
                item_name = item['item']
                item_value = _format(entry['resource'], item['amount'])
                items.append(f'{item_name} ({item_value})')
            items = '\n    '.join(items)

            label = entry['label']
            out.append(f'  {label}:\n    {items}')

        out.append('')

        model_source = data['model_source']
        out.append(f'Model source: {model_source}')

        return '\n'.join(out)


class StartupCheck(ResourceCheck):
    """
    The whole candidate configuration against the limits VPP will be started
    with. 'estimate': the candidate with the FIB entries of the running VPP
    that are not static routes; 'baseline': the running configuration, whose
    kernel taps are recreated.
    """

    @classmethod
    def build(
        cls, conf: Config, settings: dict, candidate: ResourceCounts | None
    ) -> 'StartupCheck | None':
        thresholds = Thresholds.from_settings(settings)
        if thresholds.disabled:
            return None

        running = None
        if Telemetry.vpp_running() and conf.exists_effective(['vpp']):
            running = ResourceCounts.from_config(conf, effective=True)

        candidate = candidate or ResourceCounts.from_config(conf)
        state = CommitState.of(conf)

        # vpp.py passes 'auto' buffers already computed; for a restart
        # scheduled by another script they are computed here, the same way
        limits = startup_limits(settings, candidate.lcp_taps)

        counts = candidate.with_live_fib(state.live_fib(), running)

        return cls(
            workers=counts.workers,
            cpu_cores=counts.cpu_cores,
            thresholds=thresholds,
            limits=limits,
            estimate=counts.estimate(),
            baseline=running.estimate() if running else None,
            memory_available=_get_memory_available(),
            exemption=_refusal_exemption(),
            _commit_state=state,
        )

    def vpp_restarted(self):
        """
        vpp.py restarted VPP after this startup check passed. The check
        covered the whole candidate, so runtime checks later in the commit
        have nothing to add, and the live values they would read are stale
        or not collected yet.
        """

        self._commit_state.vpp_restarted = True

    def findings(self) -> list:
        limits = dict(self.limits, kernel=self._kernel_limit(self.baseline))

        findings = []
        for resource, spec in RESOURCES.items():
            limit = limits.get(resource)
            if not limit:
                continue

            required = self.estimate.total[resource]
            level = self.thresholds.level(required, limit)
            if not level:
                continue

            if level == 'error':
                threshold = self.thresholds.error
                available = self.thresholds.error_limit(limit)
            else:
                threshold = self.thresholds.warning
                available = self.thresholds.warning_limit(limit)

            label = spec['label'].lower()
            largest = self.estimate.largest_text(resource)

            message = (
                f'VPP {label}: the configuration requires '
                f'{_format(resource, required)} with {self.workers} worker(s), '
                f'available {_format(resource, available)} '
                f'({threshold}% of {_format(resource, limit)}).\n'
                f'Largest consumers:\n{largest}\n{spec["hint"]}'
            )

            findings.append(Finding(level, resource, message))

        return findings


class RuntimeCheck(ResourceCheck):
    """
    The growth of the whole commit against the VPP that runs now.
    'estimate': the candidate on the running VPP (its workers and NICs) with
    the memory VPP holds for sticky features; 'baseline': the running
    configuration with that memory. Both include the FIB entries of the
    running VPP that are not static routes.
    """

    @classmethod
    def build(cls, conf: Config, vpp_restart: bool) -> 'ResourceCheck | None':
        # Without a running VPP there is nothing to check at runtime: vpp.py
        # starts VPP and checks the whole candidate
        if not conf.exists(['vpp']) or not conf.exists_effective(['vpp']):
            return None

        settings = _settings_with_defaults(conf)

        if vpp_restart:
            return StartupCheck.build(conf, settings, None)

        thresholds = Thresholds.from_settings(settings)
        if thresholds.disabled:
            return None

        state = CommitState.of(conf)
        running = ResourceCounts.from_config(conf, effective=True)

        # This check is about the VPP that runs now. A 'vpp settings' change
        # in the same commit only takes effect once vpp.py passed its startup
        # check and restarted VPP; scripts after that skip this check (see
        # for_runtime). Until then, and when vpp.py refuses, VPP keeps its
        # workers, NICs and memory sizes: cost the candidate's features with
        # them, against the limits of the running settings.
        candidate = ResourceCounts.from_config(conf).on_running_vpp(running)

        # Memory VPP still holds for sticky features deleted by earlier
        # commits counts as in use, whatever the last stats sample says
        held = HeldResources.update(running)
        if held:
            running = running.merge_sticky(held)

        candidate = candidate.merge_sticky(running)

        # FIB entries outside the configuration are the same before and after
        # the change: they set the current use, not the growth. Check the
        # growth first, so a commit that grows nothing never asks VPP.
        if not candidate.estimate().grows_over(running.estimate()):
            return None

        # Count every FIB entry of the running VPP, not only the static routes
        # of the configuration: dynamic routing, connected and special entries
        # take the same counters. Those counter vectors grow in steps: near a
        # step, a few more routes make VPP allocate a much larger vector at
        # once, which the live stats segment use does not show beforehand.
        # The per-route cost of the model is calibrated to include that step,
        # so the estimate over all FIB entries catches it.
        live_fib = state.live_fib()
        candidate = candidate.with_live_fib(live_fib, running)
        running = running.with_live_fib(live_fib, running)

        # The running pool was sized for the taps that existed at
        # startup; the running configuration is the closest guess. Live
        # sizes replace these where VPP reports them.
        running_settings = _settings_with_defaults(conf, effective=True)
        limits = startup_limits(running_settings, running.lcp_taps)

        # Built once per commit (see for_runtime), so these live values are
        # from before the commit applied anything. Reading them again later
        # in the commit would count earlier scripts' growth twice, once in
        # the live use and once in the delta of the whole commit.
        return cls(
            workers=candidate.workers,
            cpu_cores=candidate.cpu_cores,
            thresholds=thresholds,
            limits=limits,
            estimate=candidate.estimate(),
            baseline=running.estimate(),
            usage=Telemetry.read_usage() or {},
            memory_available=_get_memory_available(),
            exemption=_refusal_exemption(),
            _commit_state=state,
        )

    def findings(self) -> list:
        live_limits = self._live_limits(self.baseline)

        findings = []
        for resource, spec in RESOURCES.items():
            delta = self.estimate.total[resource] - self.baseline.total[resource]
            limit = live_limits.get(resource)

            if delta <= 0 or not limit:
                continue

            current = self._current(resource, self.baseline)
            projected = current + delta

            level = self.thresholds.level(projected, limit)
            if not level:
                continue

            label = 'VPP ' + spec['label'].lower()
            if level == 'error':
                available = max(0, self.thresholds.error_limit(limit) - current)
                message = (
                    f'{label}: this change requires {_format(resource, delta)} more, '
                    f'available {_format(resource, available)} below the '
                    f'{self.thresholds.error}% limit ({_format(resource, current)} '
                    f'of {_format(resource, limit)} in use).'
                )
            else:
                message = (
                    f'{label} will be {projected / limit:.0%} full after this change '
                    f'({_format(resource, projected)} of {_format(resource, limit)}, '
                    f'warning at {self.thresholds.warning}%).'
                )

            hint = RUNTIME_BUFFERS_HINT if resource == 'buffers' else spec['hint']

            largest = self.estimate.largest_text(resource, self.baseline)
            if largest:
                message += f'\nLargest consumers:\n{largest}\n{hint}'
            else:
                message += f' {hint}'

            findings.append(Finding(level, resource, message))

        return findings


class StatusReport(ResourceCheck):
    """
    Limits and current use of the running VPP, for 'show vpp status
    resources'. 'estimate': the running configuration with the memory VPP
    holds for sticky features and the live FIB entries. Checks nothing.
    """

    @classmethod
    def build(cls, conf: Config) -> 'StatusReport | None':
        if not conf.exists(['vpp']):
            return None

        counts = ResourceCounts.from_config(conf)

        held = HeldResources.load(counts.workers)
        if held:
            counts = counts.merge_sticky(held)

        counts = counts.with_live_fib(Telemetry.read_fib_counts(), counts)

        with _root_level(conf):
            settings = _settings_with_defaults(conf)

        return cls(
            workers=counts.workers,
            cpu_cores=counts.cpu_cores,
            thresholds=Thresholds.from_settings(settings),
            limits=startup_limits(settings, counts.lcp_taps),
            estimate=counts.estimate(),
            usage=Telemetry.read_usage() or {},
            memory_available=_get_memory_available(),
        )

    def status(self) -> dict:
        """Limits and current use of the running VPP"""

        live_limits = self._live_limits(self.estimate)

        resources = []
        for resource, spec in RESOURCES.items():
            limit = live_limits.get(resource)
            live = self.usage.get(resource)
            current = self._current(resource, self.estimate)

            utilization = round(current * 100 / limit, 1) if limit else None

            largest = []
            for label, amount in self.estimate.largest(resource, count=5):
                largest.append({'item': label, 'amount': amount})

            available = None
            if limit:
                error_limit = self.thresholds.error_limit(limit)
                available = max(0, error_limit - current)

            resources.append(
                {
                    'resource': resource,
                    'label': spec['label'],
                    'unit': spec['unit'],
                    'limit': limit,
                    'used_live': live.used if live else None,
                    'estimated': self.estimate.total[resource],
                    'utilization': utilization,
                    'largest': largest,
                    'available': available,
                }
            )

        return {
            'workers': self.workers,
            'cpu_cores': self.cpu_cores,
            'thresholds': {
                'warning': self.thresholds.warning,
                'error': self.thresholds.error,
                'checks': 'disabled' if self.thresholds.disabled else 'enabled',
            },
            'live_data': bool(self.usage),
            'resources': resources,
            'model_source': cm.MODEL_SOURCE,
        }
