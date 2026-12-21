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

# Cost model used by the VPP resource checks (vyos.vpp.config_resource_checks.capacity).
#
# All values were measured on VyOS with the specific VPP version
# shipped in that image and VyOS's default VPP memory settings, without traffic.
# Re-measure and update this file whenever the bundled VPP version changes.
#
# Value formats:
#   - a number: constant, independent of the number of workers
#   - a 3-tuple: measured at W = 0 / 3 / 6 workers (cpu-cores = W + 1); values
#     for other W are interpolated linearly, beyond W = 6 extrapolated from the
#     last segment (see value_at())
#
# Units: bytes for 'heap', 'statseg', 'statseg_per_thread' and 'kernel',
# buffers for 'buffers'. 'statseg_per_thread' is multiplied by W + 1.
#
# Objects were measured up to 100 per sweep (1,000 for routes, 4,096 inside
# hosts for CGNAT); larger counts are linear extrapolations.

MODEL_SOURCE = (
    'VyOS with VPP version 25.10.0-73~vyos20261216180312.08cd9417e (December 2026)'
)

# Worker counts at which the 3-tuples below were measured
MEASURED_WORKERS = (0, 3, 6)

KiB = 1 << 10
MiB = 1 << 20

# Every linux-cp tap takes 256 packet buffers per worker (at least one)
TAP_BUFFERS_PER_WORKER = 256

# VPP itself with the VyOS base configuration and no features.
# 'buffers' excludes the taps of the DPDK NICs, which are counted as
# 'ethernet' objects (measured: 515 + 2 x 256 x max(1, W) buffers in use).
BASE = {
    'heap': (53.0 * MiB, 77.9 * MiB, 103.1 * MiB),
    'statseg': (0.55 * MiB, 0.95 * MiB, 1.10 * MiB),
    'buffers': 515,
}

# One-time costs, paid when the first object of a feature is configured.
# 'sticky': VPP does not free this memory when the feature is deleted;
# only a VPP restart does.
FEATURES = {
    'acl_ip': {
        'label': 'IP ACL plugin',
        'heap': (70.2 * MiB, 259.2 * MiB, 448.2 * MiB),
        'sticky': True,
    },
    'ipfix': {
        'label': 'IPFIX',
        'heap': (32.1 * MiB, 128.3 * MiB, 224.5 * MiB),
        'sticky': True,
    },
    'nat44': {
        'label': 'NAT44',
        'heap': (29.3 * MiB, 99.1 * MiB, 175.1 * MiB),
        'sticky': False,
    },
    # The first bridge and the first xconnect were measured in separate
    # sweeps (30 MiB each). Both set up the L2 tables, so with both
    # configured this may count up to 30 MiB too much.
    'bridge': {
        'label': 'L2 bridging (first bridge)',
        'heap': 30.0 * MiB,
        'sticky': True,
    },
    'xconnect': {
        'label': 'L2 cross-connect (first xconnect)',
        'heap': 30.0 * MiB,
        'sticky': True,
    },
    'sflow': {
        'label': 'sFlow',
        'heap': (1.1 * MiB, 2.8 * MiB, 4.5 * MiB),
        'sticky': True,
    },
    'vrf': {
        'label': 'VRF support (first VRF)',
        'heap': 0.75 * MiB,
        'sticky': True,
    },
    'static_arp': {
        'label': 'static ARP (first entry)',
        'heap': 0.16 * MiB,
        'sticky': False,
    },
}

# Cost per object.
# 'tap': the object gets a linux-cp kernel tap (buffers + kernel memory)
OBJECTS = {
    'ethernet': {
        'label': 'VPP Ethernet interfaces',
        'heap': (58.6 * KiB, 150 * KiB, 242 * KiB),
        'statseg': 128 * KiB,
        'buffers': 256,
        'tap': True,
        'kernel': 6.8 * MiB,
    },
    'loopback': {
        'label': 'VPP loopback interfaces',
        'heap': (64 * KiB, 113 * KiB, 167 * KiB),
        'statseg': (4 * KiB, 6.5 * KiB, 9 * KiB),
        'tap': True,
        'kernel': 6.8 * MiB,
    },
    # Costs the same as a loopback (it has a tap too)
    'bonding': {
        'label': 'VPP bonding interfaces',
        'heap': (64 * KiB, 113 * KiB, 167 * KiB),
        'statseg': (4 * KiB, 6.5 * KiB, 9 * KiB),
        'tap': True,
        'kernel': 6.8 * MiB,
    },
    'vxlan': {
        'label': 'VXLAN interfaces',
        'heap': (47 * KiB, 90 * KiB, 143 * KiB),
        'statseg': (4 * KiB, 6.5 * KiB, 9 * KiB),
        'tap': True,
        'kernel': 6.8 * MiB,
    },
    'gre': {
        'label': 'GRE interfaces',
        'heap': (47 * KiB, 90 * KiB, 143 * KiB),
        'statseg': (4 * KiB, 6.5 * KiB, 9 * KiB),
        'tap': True,
        'kernel': 3.8 * MiB,
    },
    'ipip': {
        'label': 'IPIP interfaces',
        'heap': (47 * KiB, 90 * KiB, 143 * KiB),
        'statseg': (4 * KiB, 6.5 * KiB, 9 * KiB),
        'tap': True,
        'kernel': 3.8 * MiB,
    },
    # VLAN on an Ethernet, loopback or bond; no tap of its own
    'vlan': {
        'label': 'VLAN interfaces',
        'heap': 33.5 * KiB,
        'statseg': (5.1 * KiB, 8.31 * KiB, 11.52 * KiB),
    },
    # Beyond the one-time cost and the member interfaces: ~0 measured
    'bridge': {
        'label': 'bridges',
    },
    'xconnect': {
        'label': 'xconnects',
    },
    'ipv4_route': {
        'label': 'IPv4 routes',
        'heap': 280,
        'statseg_per_thread': 64,
    },
    'ipv6_route': {
        'label': 'IPv6 routes',
        'heap': 315,
        'statseg_per_thread': 64,
    },
    # FIB entries that are not static routes of the configuration: routes
    # from dynamic routing, connected and interface host (/32, /128) routes,
    # default and special entries. Only known from the running FIB ('show ip
    # fib summary'). Not measured separately; assumed to cost the same as a
    # static route.
    'ipv4_fib_other': {
        'label': 'other IPv4 FIB entries (dynamic, connected, special)',
        'heap': 280,
        'statseg_per_thread': 64,
    },
    'ipv6_fib_other': {
        'label': 'other IPv6 FIB entries (dynamic, connected, special)',
        'heap': 315,
        'statseg_per_thread': 64,
    },
    'address': {
        'label': 'interface addresses',
        'heap': 0.66 * KiB,
        'statseg_per_thread': 42,
    },
    'static_arp': {
        'label': 'static ARP entries',
        'heap': 1.3 * KiB,
        'statseg_per_thread': 62,
    },
    'vrf': {
        'label': 'VRFs',
        'heap': 411 * KiB,
        'statseg': (1.6 * KiB, 6.3 * KiB, 19 * KiB),
        'sticky': True,
    },
    'acl_ip_rule': {
        'label': 'IP ACL rules',
        'heap': 248,
        'statseg_per_thread': 24,
    },
    'acl_ip_binding': {
        'label': 'IP ACL interface bindings',
        'heap': 0.76 * KiB,
    },
    'acl_mac_rule': {
        'label': 'MAC ACL rules',
        'heap': 32,
    },
    'nat44_static': {
        'label': 'NAT44 static rules',
        'heap': 0.7 * KiB,
        'statseg_per_thread': 37,
    },
    'nat44_exclude': {
        'label': 'NAT44 exclude rules',
        'heap': 0.75 * KiB,
        'statseg_per_thread': 37,
    },
    'cgnat_host': {
        'label': 'CGNAT inside hosts',
        'heap': 24_000,
    },
    'cgnat_rule': {
        'label': 'CGNAT rules',
        'statseg_per_thread': 48,
    },
    'cgnat_exclude': {
        'label': 'CGNAT exclude rules',
        'heap': 42,
    },
    'sflow_interface': {
        'label': 'sFlow interfaces',
        'heap': 0.4 * KiB,
    },
    'ipfix_interface': {
        'label': 'IPFIX interfaces',
        'heap': 0.3 * KiB,
    },
}


def value_at(spec, workers: int) -> float:
    """Value of a cost spec at the given number of workers"""

    if spec is None:
        return 0

    if isinstance(spec, (int, float)):
        return spec

    points = list(zip(MEASURED_WORKERS, spec))
    if workers <= points[0][0]:
        return points[0][1]

    for (w1, v1), (w2, v2) in zip(points, points[1:]):
        if workers <= w2:
            return v1 + (v2 - v1) * (workers - w1) / (w2 - w1)

    # Beyond the last measured point: extend the last segment
    (w1, v1), (w2, v2) = points[-2], points[-1]
    return v2 + (v2 - v1) * (workers - w2) / (w2 - w1)


def tap_buffers(workers: int) -> int:
    """Packet buffers taken by one linux-cp tap"""

    return TAP_BUFFERS_PER_WORKER * max(1, workers)
