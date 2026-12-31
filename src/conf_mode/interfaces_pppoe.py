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

from sys import exit

from vyos.config import Config
from vyos.configdict import get_interface_dict
from vyos.configdict import is_node_changed
from vyos.configdict import is_vrf_changed
from vyos.configdep import set_dependents
from vyos.configdep import call_dependents
from vyos.configverify import verify_authentication
from vyos.configverify import verify_source_interface
from vyos.configverify import verify_vrf
from vyos.configverify import verify_mtu_ipv6
from vyos.configverify import verify_mirror_redirect
from vyos.ifconfig import PPPoEIf
from vyos.template import render
from vyos.utils.dict import dict_search
from vyos.utils.process import call
from vyos.utils.process import is_systemd_service_running
from vyos.base import Warning
from vyos import ConfigError
from vyos import airbag
airbag.enable()

def get_config(config=None):
    """
    Retrieve CLI config as dictionary. Dictionary can never be empty, as at least the
    interface name will be added or a deleted flag
    """
    if config:
        conf = config
    else:
        conf = Config()
    base = ['interfaces', 'pppoe']
    ifname, pppoe = get_interface_dict(conf, base)

    # We should only terminate the PPPoE session if critical parameters change.
    # All parameters that can be changed on-the-fly (like interface description)
    # should not lead to a reconnect!
    for options in [
        'access-concentrator',
        'connect-on-demand',
        'service-name',
        'source-interface',
        'vrf',
        'no-default-route',
        'authentication',
        'host-uniq',
        'dhcpv6-options',
        'ipv6',
        'idle-timeout',
        'local-address',
        'remote-address',
    ]:
        if is_node_changed(conf, base + [ifname, options]):
            pppoe.update({'shutdown_required': {}})
            # bail out early - no need to further process other nodes
            break

    if 'deleted' not in pppoe:
        # We always set the MRU value to the MTU size. This code path only re-creates
        # the old behavior if MRU is not set on the CLI.
        if 'mru' not in pppoe:
            pppoe['mru'] = pppoe['mtu']

    # Check vrf membership, to ensure firewall is updated
    if is_vrf_changed(conf, ifname):
        set_dependents('firewall', conf)

    return pppoe

def verify(pppoe):
    if 'deleted' in pppoe:
        # bail out early
        return None

    verify_source_interface(pppoe)
    verify_authentication(pppoe)
    verify_vrf(pppoe)
    verify_mtu_ipv6(pppoe)
    verify_mirror_redirect(pppoe)

    if {'connect_on_demand', 'vrf'} <= set(pppoe):
        raise ConfigError('On-demand dialing and VRF cannot be used at the same time')

    # pppd refuses to start in demand mode without fixed IPv6 link-local
    # interface identifiers on both ends. Same IPv6 condition as in peer.j2,
    # an empty "ipv6" node left behind by a delete enables IPv6 as well
    if 'connect_on_demand' in pppoe and (
            'ipv6' in pppoe or
            dict_search('dhcpv6_options.pd', pppoe) is not None or
            ('address' in pppoe and 'dhcpv6' in pppoe['address'])):
        raise ConfigError('On-demand dialing cannot be used with IPv6, remove '
                          '"ipv6", "address dhcpv6" and "dhcpv6-options pd"')

    if 'idle_timeout' in pppoe and 'connect_on_demand' not in pppoe:
        Warning('PPPoE "idle-timeout" only applies with "connect-on-demand", '
                'option ignored')

    # both MTU and MRU have default values, thus we do not need to check
    # if the key exists
    if int(pppoe['mru']) > int(pppoe['mtu']):
        raise ConfigError('PPPoE MRU needs to be lower then MTU!')

    return None

def generate(pppoe):
    # set up configuration file path variables where our templates will be
    # rendered into
    ifname = pppoe['ifname']
    config_pppoe = f'/etc/ppp/peers/{ifname}'

    if 'deleted' in pppoe or 'disable' in pppoe:
        if os.path.exists(config_pppoe):
            os.unlink(config_pppoe)

        return None

    # Create PPP configuration files
    render(config_pppoe, 'pppoe/peer.j2', pppoe, permission=0o640)

    return None

def apply(pppoe):
    ifname = pppoe['ifname']
    if 'deleted' in pppoe or 'disable' in pppoe:
        if os.path.isdir(f'/sys/class/net/{ifname}'):
            p = PPPoEIf(ifname)
            p.remove()
        call(f'systemctl stop ppp@{ifname}.service')
        
        # run the dependents and return
        call_dependents()
        return None

    # reconnect should only be necessary when certain config options change,
    # like ACS name, authentication ... (see get_config() for details)
    if ((not is_systemd_service_running(f'ppp@{ifname}.service')) or
        'shutdown_required' in pppoe):

        # cleanup system (e.g. FRR routes first)
        if os.path.isdir(f'/sys/class/net/{ifname}'):
            p = PPPoEIf(ifname)
            p.remove()

        call(f'systemctl restart ppp@{ifname}.service')
        # When interface comes "live" a hook is called:
        # /etc/ppp/ip-up.d/99-vyos-pppoe-callback
        # which triggers PPPoEIf.update()
    else:
        if os.path.isdir(f'/sys/class/net/{ifname}'):
            p = PPPoEIf(ifname)
            p.update(pppoe)

    # run the dependents
    call_dependents()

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
