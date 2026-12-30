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

import re
import contextlib

from json import loads
from vyos.utils.network import interface_exists
from vyos.utils.process import popen

# These drivers do not support using ethtool to change the speed, duplex, or
# flow control settings
_drivers_without_speed_duplex_flow = ['vmxnet3', 'virtio_net', 'xen_netfront',
                                      'iavf', 'ice', 'i40e', 'hv_netvsc', 'veth', 'ixgbevf',
                                      'tun', 'vif']

# These drivers report the link autoneg state as pause autoneg and reject any
# "ethtool --pause autoneg" request that differs from it
_drivers_pause_autoneg_follows_link = ['i40e', 'ice']

_drivers_without_mac_change = ['ena']
# enable interface bonding will change the interface MAC address, thus all drivers
# not supporting MAC address change, also do not support bonding
_drivers_without_bonding_support = _drivers_without_mac_change + []

class Ethtool:
    """
    Class is used to retrieve and cache information about an ethernet adapter
    """
    # dictionary containing driver features, it will be populated on demand and
    # the content will look like:
    # [{'esp-hw-offload': {'active': False, 'fixed': True, 'requested': False},
    #   'esp-tx-csum-hw-offload': {'active': False,
    #                              'fixed': True,
    #                              'requested': False},
    #   'fcoe-mtu': {'active': False, 'fixed': True, 'requested': False},
    #   'generic-receive-offload': {'active': True,
    #                               'fixed': False,
    #                               'requested': True},
    #   'generic-segmentation-offload': {'active': True,
    #                                    'fixed': False,
    #                                    'requested': True},
    #   'highdma': {'active': True, 'fixed': False, 'requested': True},
    #   'ifname': 'eth0',
    #   'l2-fwd-offload': {'active': False, 'fixed': True, 'requested': False},
    #   'large-receive-offload': {'active': False,
    #                             'fixed': False,
    #                             'requested': False},
    # ...
    _features = { }
    # dictionary containing available interface speed and duplex settings
    # {
    #   '10'  : {'full': '', 'half': ''},
    #   '100' : {'full': '', 'half': ''},
    #   '1000': {'full': ''}
    #  }
    _ring_buffer = None
    _driver_name = None
    _flow_control = None
    _channels = ''
    _coalesce = None
    _hw_timestamp_filters = None

    def __init__(self, ifname):
        # Get driver used for interface
        if not interface_exists(ifname):
            raise ValueError(f'Interface "{ifname}" does not exist!')

        out, _ = popen(f'ethtool --driver {ifname}')
        driver = re.search(r'driver:\s(\w+)', out)
        if driver:
            self._driver_name = driver.group(1)

        # Build a dictionary of supported link-speed and duplex settings.
        # [ {
        #     "ifname": "eth0",
        #     "supported-ports": [ "TP" ],
        #     "supported-link-modes": [ "10baseT/Half","10baseT/Full","100baseT/Half","100baseT/Full","1000baseT/Full" ],
        #     "supported-pause-frame-use": "Symmetric",
        #     "supports-auto-negotiation": true,
        #     "supported-fec-modes": [ ],
        #     "advertised-link-modes": [ "10baseT/Half","10baseT/Full","100baseT/Half","100baseT/Full","1000baseT/Full" ],
        #     "advertised-pause-frame-use": "Symmetric",
        #     "advertised-auto-negotiation": true,
        #     "advertised-fec-modes": [ ],
        #     "speed": 1000,
        #     "duplex": "Full",
        #     "auto-negotiation": false,
        #     "port": "Twisted Pair",
        #     "phyad": 1,
        #     "transceiver": "internal",
        #     "supports-wake-on": "pumbg",
        #     "wake-on": "g",
        #     "current-message-level": 7,
        #     "link-detected": true
        # } ]
        out, _ = popen(f'ethtool --json {ifname}')
        self._base_settings = loads(out)[0]

        # Now populate driver features
        out, _ = popen(f'ethtool --json --show-features {ifname}')
        self._features = loads(out)[0]

        # Get information about NIC ring buffers
        out, err = popen(f'ethtool --json --show-ring {ifname}')
        if not bool(err):
            self._ring_buffer = loads(out)[0]

        # Get current flow control settings, but this is not supported by
        # all NICs (e.g. vmxnet3 does not support is)
        out, err = popen(f'ethtool --json --show-pause {ifname}')
        if not bool(err):
            self._flow_control = loads(out)[0]

        # Get information about NIC channels
        out, err = popen(f'ethtool --show-channels {ifname}')
        if not bool(err):
            self._channels = out.lower()

        # Imported here rather than at module scope: vyos.netlink.* imports
        # pyroute2, which is by far the largest single cost on the vyos.ifconfig
        # import path. Only code that actually constructs an Ethtool needs it.
        from vyos.netlink import coalesce
        from vyos.netlink import timestamp

        # Get information about NIC coalesce settings
        with contextlib.suppress(coalesce.CoalesceError, coalesce.GeneralNetlinkError):
            self._coalesce = coalesce.get_coalesce(ifname)

        # Get supported hardware timestamp receive filters
        with contextlib.suppress(timestamp.TsInfoError, timestamp.GeneralNetlinkError):
            self._hw_timestamp_filters = timestamp.get_hw_timestamp_filters(ifname)

    def check_auto_negotiation_supported(self):
        """ Check if the NIC supports changing auto-negotiation """
        return self._base_settings['supports-auto-negotiation']

    def get_auto_negotiation(self):
        return self._base_settings['supports-auto-negotiation'] and self._base_settings['auto-negotiation']

    def get_driver_name(self):
        return self._driver_name

    def _get_generic(self, feature):
        """
        Generic method to read self._features and return a tuple for feature
        enabled and feature is fixed.

        In case of a missing key, return "fixed = True and enabled = False"
        """
        active = False
        fixed = True
        if feature in self._features:
            active = bool(self._features[feature]['active'])
            fixed = bool(self._features[feature]['fixed'])
        return active, fixed

    def get_rx_checksumming(self):
        return self._get_generic('rx-checksumming')

    def get_generic_receive_offload(self):
        return self._get_generic('generic-receive-offload')

    def get_generic_segmentation_offload(self):
        return self._get_generic('generic-segmentation-offload')

    def get_hw_tc_offload(self):
        return self._get_generic('hw-tc-offload')

    def get_large_receive_offload(self):
        return self._get_generic('large-receive-offload')

    def get_scatter_gather(self):
        return self._get_generic('scatter-gather')

    def get_tcp_segmentation_offload(self):
        return self._get_generic('tcp-segmentation-offload')

    def get_ring_buffer_max(self, rx_tx):
        # Configuration of RX/TX ring-buffers is not supported on every device,
        # thus when it's impossible return None
        if rx_tx not in ['rx', 'tx']:
            raise ValueError('Ring-buffer type must be either "rx" or "tx"')
        value = self._ring_buffer.get(f'{rx_tx}-max') if self._ring_buffer else None
        return str(value) if value is not None else None

    def get_ring_buffer(self, rx_tx):
        # Configuration of RX/TX ring-buffers is not supported on every device,
        # thus when it's impossible return None
        if rx_tx not in ['rx', 'tx']:
            raise ValueError('Ring-buffer type must be either "rx" or "tx"')
        value = self._ring_buffer.get(rx_tx) if self._ring_buffer else None
        return str(value) if value is not None else None

    def check_speed_duplex(self, speed, duplex):
        """ Check if the passed speed and duplex combination is supported by
        the underlying network adapter. """
        if isinstance(speed, int):
            speed = str(speed)
        if speed != 'auto' and not speed.isdigit():
            raise ValueError(f'Value "{speed}" for speed is invalid!')
        if duplex not in ['auto', 'full', 'half']:
            raise ValueError(f'Value "{duplex}" for duplex is invalid!')

        if speed == 'auto' and duplex == 'auto':
            return True

        if self.get_driver_name() in _drivers_without_speed_duplex_flow:
            return False

        # ['10baset/half', '10baset/full', '100baset/half', '100baset/full', '1000baset/full', '2500basex/full', '10000basekx4/full', '10000basesr/full']
        tmp = [x.lower() for x in self._base_settings['supported-link-modes']]
        if any(f'{speed}base' in item and f'/{duplex}' in item for item in tmp):
            return True
        return False

    def check_flow_control(self):
        """ Check if the NIC supports flow-control """
        return bool(self._flow_control)

    def check_pause_autoneg_follows_link(self):
        """ Check if pause autoneg is bound to the link autoneg state """
        return self.get_driver_name() in _drivers_pause_autoneg_follows_link

    def get_flow_control(self):
        if self._flow_control == None:
            raise ValueError('Interface does not support changing '\
                             'flow-control settings!')

        if self.check_pause_autoneg_follows_link():
            fc = self._flow_control
            return 'on' if fc['rx'] or fc['tx'] else 'off'
        return 'on' if bool(self._flow_control['autonegotiate']) else 'off'

    def get_channels(self, rx_tx_comb):
        """
        Get both the pre-set maximum and current value for a given channel type.

        Args:
            rx_tx_comb (str): Channel type, one of "rx", "tx", or "combined".

        Returns:
            list[int]: [maximum, current] values for the channel,
                       or an empty list if not supported.
        """
        if rx_tx_comb not in ['rx', 'tx', 'combined']:
            raise ValueError('Channel type must be either "rx", "tx" or "combined"')
        matches = re.findall(rf'{rx_tx_comb}:\s+(\d+)', self._channels)

        return [int(value) for value in matches]

    def check_mac_change(self) -> bool:
        """ Check if ethernet drivers supports changing MAC address """
        return bool(self.get_driver_name() not in _drivers_without_mac_change)

    def check_bonding(self) -> bool:
        """ Check if ethernet drivers supports bonding """
        return bool(self.get_driver_name() not in _drivers_without_bonding_support)

    def check_coalesce(self, setting_name=None):
        """Check if the NIC supports 'coalesce' parameter(s)"""

        if not self._coalesce:
            return False

        return self._coalesce.get(setting_name) is not None if setting_name else True

    def get_coalesce(self):
        """Get all 'coalesce' parameters for the interface"""

        return self._coalesce.copy() if self._coalesce else {}

    def get_hw_timestamp_filters(self):
        """Get supported hardware timestamp receive filter names"""
        return self._hw_timestamp_filters or set()
