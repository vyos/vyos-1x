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

from glob import glob

from vyos.base import Warning
from vyos.ethtool import Ethtool
from vyos.ifconfig.ifname_store import permanent_mac
from vyos.ifconfig.ifname_store import recorded_mac
from vyos.ifconfig.interface import Interface
from vyos.utils.dict import dict_search
from vyos.utils.file import read_file
from vyos.utils.network import get_interface_config
from vyos.utils.process import run
from vyos.utils.assertion import assert_list


@Interface.register
class EthernetIf(Interface):
    """
    Abstraction of a Linux Ethernet Interface
    """

    definition = {
        **Interface.definition,
        **{
            'section': 'ethernet',
            'prefixes': ['lan', 'eth', 'eno', 'ens', 'enp', 'enx'],
            'bondable': True,
            'broadcast': True,
            'bridgeable': True,
            'eternal': '(lan|eth|eno|ens|enp|enx)[0-9]+$',
        },
    }

    @staticmethod
    def feature(ifname, option, value):
        run(f'ethtool --features {ifname} {option} {value}')
        return False

    _command_set = {
        **Interface._command_set,
        **{
            'gro': {
                'validate': lambda v: assert_list(v, ['on', 'off']),
                'possible': lambda i, v: EthernetIf.feature(i, 'gro', v),
            },
            'rx': {
                'validate': lambda v: assert_list(v, ['on', 'off']),
                'possible': lambda i, v: EthernetIf.feature(i, 'rx', v),
            },
            'gso': {
                'validate': lambda v: assert_list(v, ['on', 'off']),
                'possible': lambda i, v: EthernetIf.feature(i, 'gso', v),
            },
            'hw-tc-offload': {
                'validate': lambda v: assert_list(v, ['on', 'off']),
                'possible': lambda i, v: EthernetIf.feature(i, 'hw-tc-offload', v),
            },
            'lro': {
                'validate': lambda v: assert_list(v, ['on', 'off']),
                'possible': lambda i, v: EthernetIf.feature(i, 'lro', v),
            },
            'sg': {
                'validate': lambda v: assert_list(v, ['on', 'off']),
                'possible': lambda i, v: EthernetIf.feature(i, 'sg', v),
            },
            'tso': {
                'validate': lambda v: assert_list(v, ['on', 'off']),
                'possible': lambda i, v: EthernetIf.feature(i, 'tso', v),
            },
        },
    }

    # T5862: clamped against the adapter maximum wherever it is used
    DEFAULT_MTU = '1500'

    @staticmethod
    def get_bond_member_allowed_options() -> list:
        """
        Return list of options which are allowed for changing,
        when interface is a bond member
        :return: List of interface options
        :rtype: list
        """
        bond_allowed_sections = [
            'description',
            'disable',
            'disable_flow_control',
            'disable_link_detect',
            'duplex',
            'eapol.ca_certificate',
            'eapol.certificate',
            'eapol.passphrase',
            'mirror.egress',
            'mirror.ingress',
            'offload.gro',
            'offload.gso',
            'offload.lro',
            'offload.rfs',
            'offload.rps',
            'offload.rx',
            'offload.sg',
            'offload.tso',
            'redirect',
            'ring_buffer.rx',
            'ring_buffer.tx',
            'speed',
        ]
        return bond_allowed_sections

    def __init__(self, ifname, **kargs):
        super().__init__(ifname, **kargs)
        self.ethtool = Ethtool(ifname)

    def _create(self):
        # we cannot create this interface as it is managed by the Kernel
        pass

    def remove(self):
        """
        Return the interface to the state the Kernel gave it.

        An ethernet interface is owned by the Kernel and - like 'lo' - can not
        be removed, so deleting its configuration means resetting the port
        rather than tearing it down: addresses flushed, MTU and hardware
        address back to the Kernel default and the link left up. Leaving it
        admin-down stranded a port with nothing left to bring it back, a
        released bond member included.

        Example:
        >>> from vyos.ifconfig import EthernetIf
        >>> i = EthernetIf('eth0')
        >>> i.remove()
        """

        # T7813: the base class removes all VLAN sub-interfaces and flushes the
        # addresses of this interface - both require a link which is still up so
        # a DHCP client can return its lease. A physical interface is "eternal"
        # and thus survives this call.
        super().remove()

        if not self.exists(self.ifname):
            return

        # undo what the configuration changed about the hardware itself, but
        # not while the port is still enslaved: a bond owns its members'
        # address and MTU, so resetting them here would leave the member out
        # of step with the bond it is still in. Releasing it runs this again.
        tmp = get_interface_config(self.ifname)
        if dict_search('linkinfo.info_slave_kind', tmp) != 'bond':
            # what naming recorded first: a driver which cannot report a
            # permanent address reports the current one instead, which is the
            # custom address still on the port at this point
            mac = recorded_mac(self.ifname) or permanent_mac(self.ifname)
            if mac:
                self.set_mac(mac)

            mtu = min(int(EthernetIf.DEFAULT_MTU), int(self.get_max_mtu()))
            self.set_mtu(str(mtu))

        self.set_admin_state('up')

    def set_flow_control(self, enable, warn=True):
        """
        Changes the pause parameters of the specified Ethernet device.

        @param enable: true -> enable pause frames, false -> disable pause frames
        @param warn: CLI node changed in this commit - display a warning if the
                     driver does not support the change

        Example:
        >>> from vyos.ifconfig import EthernetIf
        >>> i = EthernetIf('eth0')
        >>> i.set_flow_control(True)
        """
        ifname = self.config['ifname']

        if enable not in ['on', 'off']:
            raise ValueError('Value out of range')

        if not self.ethtool.check_flow_control():
            self._debug_msg(
                'NIC driver does not support changing flow control settings!'
            )
            return False

        autoneg = f'autoneg {enable} '
        if self.ethtool.check_pause_autoneg_follows_link():
            # Changing pause parameters restarts the link on these drivers,
            # only apply it when the CLI node changed in this commit
            if not warn:
                return None
            autoneg = ''

        current = self.ethtool.get_flow_control()
        if current != enable:
            # Assemble command executed on system. Unfortunately there is no way
            # to change this setting via sysfs
            cmd = f'ethtool --pause {ifname} {autoneg}tx {enable} rx {enable}'
            output, code = self._popen(cmd)
            if code and warn:
                Warning(f'could not change "{ifname}" flow control setting!')
            return output
        return None

    def set_speed_duplex(self, speed, duplex):
        """
        Set link speed in Mbit/s and duplex.

        @speed can be any link speed in MBit/s, e.g. 10, 100, 1000 auto
        @duplex can be half, full, auto

        Example:
        >>> from vyos.ifconfig import EthernetIf
        >>> i = EthernetIf('eth0')
        >>> i.set_speed_duplex('auto', 'auto')
        """
        ifname = self.config['ifname']

        if speed not in [
            'auto',
            '10',
            '100',
            '1000',
            '2500',
            '5000',
            '10000',
            '25000',
            '40000',
            '50000',
            '100000',
            '400000',
        ]:
            raise ValueError('Value out of range (speed)')

        if duplex not in ['auto', 'full', 'half']:
            raise ValueError('Value out of range (duplex)')

        if not self.ethtool.check_speed_duplex(speed, duplex):
            Warning(f'changing speed/duplex setting on "{ifname}" is unsupported!')
            return

        if not self.ethtool.check_auto_negotiation_supported():
            Warning(f'changing auto-negotiation setting on "{ifname}" is unsupported!')
            return

        # Get current speed and duplex settings:
        ifname = self.config['ifname']
        if self.ethtool.get_auto_negotiation():
            if speed == 'auto' and duplex == 'auto':
                # bail out early as nothing is to change
                return
        else:
            # XXX: read in current speed and duplex settings
            # There are some "nice" NICs like AX88179 which do not support
            # reading the speed thus we simply fallback to the supplied speed
            # to not cause any change here and raise an exception.
            cur_speed = read_file(f'/sys/class/net/{ifname}/speed', speed)
            cur_duplex = read_file(f'/sys/class/net/{ifname}/duplex', duplex)
            if (cur_speed == speed) and (cur_duplex == duplex):
                # bail out early as nothing is to change
                return

        cmd = ['ethtool', '--change', ifname]
        try:
            if speed == 'auto' or duplex == 'auto':
                cmd += ['autoneg', 'on']
            else:
                cmd += ['speed', str(speed), 'duplex', str(duplex), 'autoneg', 'off']
            return self._cmdl(cmd)
        except PermissionError:
            # Some NICs do not tell that they don't support settings speed/duplex,
            # but they do not actually support it either.
            # In that case it's probably better to ignore the error
            # than end up with a broken config.
            print(
                'Warning: could not set speed/duplex settings: operation not permitted!'
            )

    def _set_offload(self, feature, name, state, enabled, fixed, warn):
        """
        Common helper for all ethtool offload features. Only alter the setting
        if it differs from the current one - and if the driver has it pinned
        (fixed) we can not change it at all. T9228: only tell the user about
        the missing driver support if the CLI node was changed in this commit.
        """
        if enabled == state:
            return False
        if not fixed:
            return self.set_interface(feature, 'on' if state else 'off')
        if warn:
            Warning(f'Adapter does not support changing {name} settings!')
        return False

    def set_gro(self, state, warn=True):
        """
        Enable Generic Receive Offload. State can be either True or False.

        Example:
        >>> from vyos.ifconfig import EthernetIf
        >>> i = EthernetIf('eth0')
        >>> i.set_gro(True)
        """
        if not isinstance(state, bool):
            raise ValueError('Value out of range')

        enabled, fixed = self.ethtool.get_generic_receive_offload()
        return self._set_offload(
            'gro', 'generic-receive-offload', state, enabled, fixed, warn
        )

    def set_rx(self, state, warn=True):
        """
        Enable/Disable Receive Checksum Offload.
        State can be either True or False.
        """
        if not isinstance(state, bool):
            raise ValueError('Value out of range')

        enabled, fixed = self.ethtool.get_rx_checksumming()
        return self._set_offload('rx', 'rx-checksumming', state, enabled, fixed, warn)

    def set_gso(self, state, warn=True):
        """
        Enable Generic Segmentation offload. State can be either True or False.
        Example:
        >>> from vyos.ifconfig import EthernetIf
        >>> i = EthernetIf('eth0')
        >>> i.set_gso(True)
        """
        if not isinstance(state, bool):
            raise ValueError('Value out of range')

        enabled, fixed = self.ethtool.get_generic_segmentation_offload()
        return self._set_offload(
            'gso', 'generic-segmentation-offload', state, enabled, fixed, warn
        )

    def set_hw_tc_offload(self, state, warn=True):
        """
        Enable hardware TC flow offload. State can be either True or False.
        Example:
        >>> from vyos.ifconfig import EthernetIf
        >>> i = EthernetIf('eth0')
        >>> i.set_hw_tc_offload(True)
        """
        if not isinstance(state, bool):
            raise ValueError('Value out of range')

        enabled, fixed = self.ethtool.get_hw_tc_offload()
        return self._set_offload(
            'hw-tc-offload', 'hw-tc-offload', state, enabled, fixed, warn
        )

    def set_lro(self, state, warn=True):
        """
        Enable Large Receive offload. State can be either True or False.
        Example:
        >>> from vyos.ifconfig import EthernetIf
        >>> i = EthernetIf('eth0')
        >>> i.set_lro(True)
        """
        if not isinstance(state, bool):
            raise ValueError('Value out of range')

        enabled, fixed = self.ethtool.get_large_receive_offload()
        return self._set_offload(
            'lro', 'large-receive-offload', state, enabled, fixed, warn
        )

    def set_rps(self, state):
        if not isinstance(state, bool):
            raise ValueError('Value out of range')

        rps_cpus = 0
        queues = len(glob(f'/sys/class/net/{self.ifname}/queues/rx-*'))
        if state:
            cpu_count = os.cpu_count()

            # Enable RPS on all available CPUs except CPU0 which we will not
            # utilize so the system has one spare core when it's under high
            # preasure to server other means. Linux sysfs excepts a bitmask
            # representation of the CPUs which should participate on RPS, we
            # can enable more CPUs that are physically present on the system,
            # Linux will clip that internally!
            rps_cpus = (1 << cpu_count) - 1

            # XXX: we should probably reserve one core when the system is under
            # high preasure so we can still have a core left for housekeeping.
            # This is done by masking out the lowst bit so CPU0 is spared from
            # receive packet steering.
            rps_cpus &= ~1

            # Convert the bitmask to hexadecimal chunks of 32 bits
            # Split the bitmask into chunks of up to 32 bits each
            hex_chunks = []
            for i in range(0, cpu_count, 32):
                # Extract the next 32-bit chunk
                chunk = (rps_cpus >> i) & 0xFFFFFFFF
                hex_chunks.append(f'{chunk:08x}')

            # Join the chunks with commas
            rps_cpus = ','.join(hex_chunks)

        for i in range(queues):
            self._write_sysfs(
                f'/sys/class/net/{self.ifname}/queues/rx-{i}/rps_cpus', rps_cpus
            )

        # send bitmask representation as hex string without leading '0x'
        return True

    def set_rfs(self, state):
        rfs_flow = 0
        queues = len(glob(f'/sys/class/net/{self.ifname}/queues/rx-*'))
        if state:
            global_rfs_flow = 32768
            rfs_flow = int(global_rfs_flow / queues)

        for i in range(0, queues):
            self._write_sysfs(
                f'/sys/class/net/{self.ifname}/queues/rx-{i}/rps_flow_cnt',
                rfs_flow,
            )

        return True

    def set_sg(self, state, warn=True):
        """
        Enable Scatter-Gather support. State can be either True or False.

        Example:
        >>> from vyos.ifconfig import EthernetIf
        >>> i = EthernetIf('eth0')
        >>> i.set_sg(True)
        """
        if not isinstance(state, bool):
            raise ValueError('Value out of range')

        enabled, fixed = self.ethtool.get_scatter_gather()
        return self._set_offload('sg', 'scatter-gather', state, enabled, fixed, warn)

    def set_tso(self, state, warn=True):
        """
        Enable TCP segmentation offloading. State can be either True or False.

        Example:
        >>> from vyos.ifconfig import EthernetIf
        >>> i = EthernetIf('eth0')
        >>> i.set_tso(False)
        """
        if not isinstance(state, bool):
            raise ValueError('Value out of range')

        enabled, fixed = self.ethtool.get_tcp_segmentation_offload()
        return self._set_offload(
            'tso', 'tcp-segmentation-offload', state, enabled, fixed, warn
        )

    def set_ring_buffer(self, rx_tx, size, warn=True):
        """
        Example:
        >>> from vyos.ifconfig import EthernetIf
        >>> i = EthernetIf('eth0')
        >>> i.set_ring_buffer('rx', '4096')
        """
        current_size = self.ethtool.get_ring_buffer(rx_tx)
        if current_size == size:
            # bail out early if nothing is about to change
            return None

        ifname = self.config['ifname']
        cmd = f'ethtool --set-ring {ifname} {rx_tx} {size}'
        output, code = self._popen(cmd)
        # ethtool error codes:
        #  80 - value already set
        #  81 - does not possible to set value
        if code and code != 80 and warn:
            Warning(f'could not set "{rx_tx}" ring-buffer for {ifname}')
        return output

    def set_interrupt_coalescing(self, params: dict, warn=True):
        """
        Apply ethtool coalesce settings to an interface.

        This method configures interrupt coalescing parameters for the interface
        using the netlink API.

        Args:
            params: dict containing any of the supported keys, e.g.:
              - adaptive_rx, adaptive_tx,
              - rx_usecs, rx_frames, rx_usecs_irq, rx_frames_irq,
              - tx_usecs, tx_frames, tx_usecs_irq, tx_frames_irq,
              - stats_block_usecs,
              - pkt_rate_low, pkt_rate_high,
              - rx_usecs_low, rx_frames_low,
              - tx_usecs_low, tx_frames_low,
              - rx_usecs_high, rx_frames_high,
              - tx_usecs_high, tx_frames_high,
              - sample_interval,
              - cqe_mode_rx, cqe_mode_tx,
              - tx_aggr_max_bytes, tx_aggr_max_frames, tx_aggr_time_usecs.

        Example:
        >>> from vyos.ifconfig import EthernetIf
        >>> i = EthernetIf('eth0')
        >>> i.set_interrupt_coalescing({'rx_usecs': 8, 'tx_usecs': 16})
        """

        ifname = self.config['ifname']
        output = ''

        # Nothing to apply
        if not params:
            return None

        # Imported here rather than at module scope: vyos.netlink.coalesce
        # imports pyroute2, which every consumer of vyos.ifconfig would
        # otherwise pay for on import.
        from vyos.netlink import coalesce

        # Override boolean parameters to true if they exist and supported by NIC driver
        for boolean_param in coalesce.get_all_params(boolean=True):
            supported = self.ethtool.check_coalesce(boolean_param)
            if supported:
                params[boolean_param] = boolean_param in params

        # Update interrupt coalescing parameters
        try:
            coalesce.set_coalesce(ifname, **params)
        except coalesce.CoalesceError as e:
            if warn:
                Warning(f'interrupt coalescing error: {e}')
        except coalesce.GeneralNetlinkError as e:
            if warn:
                Warning(f'netlink error: {e}')

        return output

    def set_channels(self, rx_tx_comb, queues):
        """
        Example:
        >>> from vyos.ifconfig import EthernetIf
        >>> i = EthernetIf('eth0')
        >>> i.set_channels('rx', 2)
        """
        ifname = self.config['ifname']
        cmd = f'ethtool --set-channels {ifname} {rx_tx_comb} {queues}'
        output, code = self._popen(cmd)
        # ethtool error codes:
        #  80 - value already set
        #  81 - does not possible to set value
        if code and code != 80:
            print(f'could not set "{rx_tx_comb}" channel for {ifname}')
        return output

    def set_switchdev(self, enable, warn=True):
        ifname = self.config['ifname']
        addr, code = self._popen(
            f"ethtool -i {ifname} | grep bus-info | awk '{{print $2}}'"
        )
        if code != 0:
            if warn:
                Warning(f'could not resolve PCIe address of {ifname}')
            return

        enabled = False
        state, code = self._popen(
            f"/sbin/devlink dev eswitch show pci/{addr}  | awk '{{print $3}}'"
        )
        if code == 0 and state == 'switchdev':
            enabled = True

        if enable and not enabled:
            output, code = self._popen(
                f'/sbin/devlink dev eswitch set pci/{addr} mode switchdev'
            )
            if code != 0 and warn:
                Warning(f'{ifname} does not support switchdev mode')
        elif not enable and enabled:
            self._cmdl(['/sbin/devlink', 'dev', 'eswitch', 'set', f'pci/{addr}', 'mode', 'legacy'])

    def update(self, config):
        """General helper function which works on a dictionary retrieved by
        get_config_dict(). It's main intention is to consolidate the scattered
        interface setup code and provide a single point of entry when working
        on any interface."""

        # T9228: Not all NIC drivers support changing all of the settings below.
        # The configuration is always (re-)applied, but the warning about the
        # missing driver support is only rendered if the individual CLI node was
        # changed in this commit - and not on any unrelated change.
        offload_changed = config.get('offload_changed', [])

        # disable ethernet flow control (pause frames)
        value = 'off' if 'disable_flow_control' in config else 'on'
        self.set_flow_control(value, warn='flow_control_changed' in config)

        # GRO (generic receive offload)
        self.set_gro(
            dict_search('offload.gro', config) is not None,
            warn='gro' in offload_changed,
        )

        # GSO (generic segmentation offload)
        self.set_gso(
            dict_search('offload.gso', config) is not None,
            warn='gso' in offload_changed,
        )

        # GSO (generic segmentation offload)
        self.set_hw_tc_offload(
            dict_search('offload.hw_tc_offload', config) is not None,
            warn='hw_tc_offload' in offload_changed,
        )

        # LRO (large receive offload)
        self.set_lro(
            dict_search('offload.lro', config) is not None,
            warn='lro' in offload_changed,
        )

        # RPS - Receive Packet Steering
        self.set_rps(dict_search('offload.rps', config) is not None)

        # RFS - Receive Flow Steering
        self.set_rfs(dict_search('offload.rfs', config) is not None)

        # RX (receive checksum offload)
        self.set_rx(
            dict_search('offload.rx', config) is not None, warn='rx' in offload_changed
        )

        # scatter-gather option
        self.set_sg(
            dict_search('offload.sg', config) is not None, warn='sg' in offload_changed
        )

        # TSO (TCP segmentation offloading)
        self.set_tso(
            dict_search('offload.tso', config) is not None,
            warn='tso' in offload_changed,
        )

        # Set physical interface speed and duplex
        if 'speed_duplex_changed' in config:
            if {'speed', 'duplex'} <= set(config):
                speed = config.get('speed')
                duplex = config.get('duplex')
                self.set_speed_duplex(speed, duplex)

        # Set interface ring buffer
        if 'ring_buffer' in config:
            for rx_tx, size in config['ring_buffer'].items():
                self.set_ring_buffer(rx_tx, size, warn='ring_buffer_changed' in config)

        # Set coalesce settings for the interface
        if 'interrupt_coalescing' in config:
            self.set_interrupt_coalescing(
                config['interrupt_coalescing'], warn='coalesce_changed' in config
            )

        self.set_switchdev('switchdev' in config, warn='switchdev_changed' in config)

        # call base class last
        super().update(config)

        # enable/disable EAPoL (Extensible Authentication Protocol over Local Area Network)
        self.set_eapol()
